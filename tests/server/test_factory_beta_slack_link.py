"""The Factory beta Slack link: the owner's link routes, the channel claim and the audit."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import background
from omnigent.factory.beta import kinds, slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import _cipher_down, _docs, _statements
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta import make as beta_make

make = beta_make

CHANNEL = "C0FACTORY"
BOB_HEADERS = {"X-Forwarded-Email": BOB}


def test_link_lookup_budget_covers_the_binding_quota() -> None:
    assert kinds.DOC_KINDS[slack_link.BINDING_KIND].cap <= slack_link.LINK_LOOKUP_LIMIT


def _links(project: str) -> str:
    return f"/v1/projects/{project}/factory/slack/links"


async def _project(client: httpx.AsyncClient, db_uri: str) -> str:
    """Another opted-in project of Alice's, next to the one the server was built with."""
    project = (await client.post("/v1/projects", json={"name": uuid.uuid4().hex})).json()["id"]
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    return project


async def _link(client: httpx.AsyncClient, project: str, channel: str = CHANNEL) -> httpx.Response:
    return await client.post(_links(project), json={"channel_id": channel})


def _claim(app: FastAPI, channel: str = CHANNEL) -> dict[str, Any] | None:
    doc = app.state.factory.beta.get_doc(WORKSPACE_SCOPE, slack_link.CLAIM_KIND, channel)
    return None if doc is None else doc.payload


def test_a_link_s_slack_ids_are_tidied_and_checked() -> None:
    body = SlackLinkBody(channel_id=" c0factory ", team_id="t0team", channel_name="#ops")
    assert slack_link._cleaned(body) == (CHANNEL, "T0TEAM", "ops")
    assert slack_link._cleaned(SlackLinkBody(channel_id="G0PRIVATE")) == ("G0PRIVATE", None, None)
    # A direct message's id, free text, and a team id that isn't one are refused.
    for bad in (
        {"channel_id": "D0DIRECT"},
        {"channel_id": "ops chat"},
        {"channel_id": CHANNEL, "team_id": "x"},
    ):
        with pytest.raises(OmnigentError):
            slack_link._cleaned(SlackLinkBody(**bad))


@pytest.mark.asyncio
async def test_a_same_project_link_conflict_returns_the_existing_link(
    make: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    existing = slack_link.link(
        store, project, CHANNEL, team_id=None, channel_name="ops", actor=ALICE
    )
    before = {
        scope: _docs(db_uri, scope, code)
        for scope, code in (
            (project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code),
            (WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code),
        )
    }
    lookup = slack_link._link_for
    calls = []

    def missed_once(*args: Any) -> Any:
        calls.append(args)
        return None if len(calls) == 1 else lookup(*args)

    monkeypatch.setattr(slack_link, "_link_for", missed_once)
    with _statements([store._engine]) as statements:
        assert (
            slack_link.link(
                store, project, CHANNEL, team_id=None, channel_name="changed", actor=ALICE
            )
            == existing
        )
    assert len(calls) == 2
    pages = [
        statement for statement in statements if "ORDER BY beta_factory_docs.doc_key" in statement
    ]
    assert len(pages) == 1
    assert {
        scope: _docs(db_uri, scope, code)
        for scope, code in (
            (project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code),
            (WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code),
        )
    } == before


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["first", "last", "missing"])
async def test_channel_lookup_refuses_overflow_after_one_page_without_writes(
    make: Any, db_uri: str, position: str
) -> None:
    app, _client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    workspace = current_workspace_id()
    kind = kinds.DOC_KINDS[slack_link.BINDING_KIND].code
    target = {"first": 0, "last": slack_link.PAGE_MAX, "missing": None}[position]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryDoc),
            [
                {
                    "workspace_id": workspace,
                    "project_id": project,
                    "kind": kind,
                    "doc_key": f"{index:032x}".encode(),
                    "payload": {
                        "v": 1,
                        "channel_id": CHANNEL if index == target else f"C0SEEDED{index}",
                    },
                    "updated_at": 0,
                }
                for index in range(slack_link.PAGE_MAX + 1)
            ],
        )
    before = _docs(db_uri, project, kind, workspace)
    assert len(before) == slack_link.PAGE_MAX + 1
    with _statements([store._engine]) as statements:
        with pytest.raises(
            OmnigentError, match="more Slack links than a channel lookup can read"
        ) as refused:
            slack_link.link(store, project, CHANNEL, team_id=None, channel_name=None, actor=ALICE)
    assert refused.value.code == ErrorCode.CONFLICT
    pages = [
        statement for statement in statements if "ORDER BY beta_factory_docs.doc_key" in statement
    ]
    assert len(pages) == 1 and "LIMIT" in pages[0]
    assert not any(
        statement.startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements
    )
    assert _docs(db_uri, project, kind, workspace) == before
    assert (
        _docs(db_uri, WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code, workspace)
        == {}
    )


@pytest.mark.asyncio
async def test_only_the_owner_reaches_the_link_routes_and_a_manager_is_refused(
    make: Any, db_uri: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, BOB, LEVEL_MANAGE, actor=ALICE)
    links = _links(project)
    for method, path in (
        ("GET", links),
        ("POST", links),
        ("DELETE", f"{links}/{uuid.uuid4().hex}"),
        ("GET", f"/v1/projects/{project}/factory/slack/audit"),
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
    # Linking the same channel again returns the link it has, and an id that isn't a
    # channel's is refused.
    assert (await _link(client, project)).json() == linked
    assert (await _link(client, project, "D0DIRECT")).status_code == 400
    assert (await client.get(links)).json() == {
        "object": "list",
        "data": [linked],
        "next_cursor": None,
    }

    # The list is paged by link id.
    second = (await _link(client, project, "C0SECOND")).json()
    page = (await client.get(links, params={"limit": 1})).json()
    rest = (await client.get(links, params={"limit": 1, "after": page["next_cursor"]})).json()
    assert len(page["data"]) == len(rest["data"]) == 1 and rest["next_cursor"] is None
    assert {link["id"] for link in page["data"] + rest["data"]} == {linked["id"], second["id"]}
    # The page asked for doesn't change which links a repeated request finds.
    assert (await _link(client, project, "C0SECOND")).json() == second

    assert (await client.delete(f"{links}/{linked['id']}")).json()["deleted"] is True
    assert [link["id"] for link in (await client.get(links)).json()["data"]] == [second["id"]]
    assert (await client.delete(f"{links}/{linked['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_a_claim_follows_its_link_through_unlink_and_project_delete(
    make: Any, db_uri: str
) -> None:
    """Each binding names its channel and each claim its binding, so every way a link
    ends frees the channel for another project."""
    app, client, first, _ = await make("factory", opted_in=True, people=True)
    second = await _project(client, db_uri)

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
    assert (await client.delete(f"{_links(first)}/{binding}")).is_success
    assert _claim(app) is None
    binding = await linked(second)
    assert (await client.delete(f"{_links(second)}/{binding}")).is_success

    # So does deleting the project: its claim stays for the sweep to release, and
    # another project takes the channel over meanwhile, which its audit says.
    await linked(first)
    assert (await client.delete(f"/v1/projects/{first}")).is_success
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == first
    taken = await linked(second)
    audit = (await client.get(f"/v1/projects/{second}/factory/slack/audit")).json()["data"]
    assert [(event["action"], event["took_over"]) for event in audit] == [
        ("linked", False),
        ("unlinked", False),
        ("linked", True),
    ]
    last = {key: value for key, value in audit[-1].items() if key not in ("id", "created_at")}
    assert last == {
        "action": "linked",
        "actor": ALICE,
        "binding_id": taken,
        "channel_id": CHANNEL,
        "took_over": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("down", ["decrypt", "counter", "encrypt"])
async def test_links_change_nothing_and_answer_503_while_the_cipher_is_unavailable(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    """Whichever step meets the outage: reading a link, reading a counter, or writing."""
    app, client, holder, _ = await make("factory", opted_in=True, people=True)
    taker = await _project(client, db_uri)
    # Encrypt only what's written from here on, so the outage is met in the link's own
    # reads and writes and not while the request finds its project.
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    binding = (await _link(client, holder)).json()["id"]
    unlink = f"{_links(holder)}/{binding}"

    requests = [("POST", _links(taker), {"channel_id": "C0OTHER"}), ("DELETE", unlink, None)]
    if down == "decrypt":
        # Only a failed decrypt stops the lookup of who holds the channel.
        requests.append(("POST", _links(taker), {"channel_id": CHANNEL}))
    with monkeypatch.context() as patch:
        _cipher_down(patch, cipher, down)
        responses = [
            await client.request(method, path, json=body) for method, path, body in requests
        ]
    assert [response.status_code for response in responses] == [503] * len(requests)
    assert all(response.json()["error"]["code"] == "storage_unavailable" for response in responses)
    assert all(response.headers["Retry-After"] == "1" for response in responses)
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == holder
    assert _claim(app, "C0OTHER") is None
    assert (await client.get(_links(taker))).json()["data"] == []
    # The same unlink works once the cipher is back.
    assert (await client.delete(unlink)).is_success
    assert _claim(app) is None


@pytest.mark.asyncio
async def test_audit_cipher_outage_preserves_committed_success(
    make: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    append = app.state.factory.beta.append_events
    private_marker = "audit-provider-private-marker"

    def unavailable_provider(*_args: Any) -> Any:
        raise RuntimeError(private_marker)

    def unavailable_audit(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(cipher, "encrypt", unavailable_provider)
            return append(*args, **kwargs)

    monkeypatch.setattr(app.state.factory.beta, "append_events", unavailable_audit)
    with caplog.at_level(logging.WARNING, logger=slack_link.__name__):
        response = await _link(client, project)
        assert response.status_code == 200, response.text
        binding = response.json()["id"]
        assert _claim(app) is not None
        assert (await client.get(_links(project))).json()["data"] == [response.json()]
        assert (await client.delete(f"{_links(project)}/{binding}")).status_code == 200
    assert _claim(app) is None
    assert (await client.get(_links(project))).json()["data"] == []
    assert (await client.get(f"/v1/projects/{project}/factory/slack/audit")).json()["data"] == []
    assert sum("Couldn't record a Slack link change" in r.message for r in caplog.records) == 2
    assert private_marker not in caplog.text
    assert all(
        record.exc_info is None for record in caplog.records if record.name == slack_link.__name__
    )


@pytest.mark.asyncio
async def test_link_and_audit_lists_skip_unsupported_payload_versions(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    # Ordered ids put a future version on an empty first page with a valid cursor.
    for number, version in enumerate((2, 1), start=1):
        store.put_with_claim(
            project,
            slack_link.BINDING_KIND,
            f"{number:032x}",
            {"v": version, "channel_id": f"C0VERSION{number}"},
            claim_kind=slack_link.CLAIM_KIND,
        )
    store.append_events(project, slack_link.AUDIT_STREAM, [{"v": 2, "action": "future"}])
    clock = store._clock
    store._clock = lambda: clock() + 1
    store.append_events(project, slack_link.AUDIT_STREAM, [{"v": 1, "action": "linked"}])
    for path, field, expected in (
        (_links(project), "channel_id", "C0VERSION2"),
        (f"/v1/projects/{project}/factory/slack/audit", "action", "linked"),
    ):
        page = (await client.get(path, params={"limit": 1})).json()
        assert page["data"] == [] and page["next_cursor"] is not None
        rest = (await client.get(path, params={"after": page["next_cursor"]})).json()
        assert [item[field] for item in rest["data"]] == [expected]
        assert rest["next_cursor"] is None


@pytest.mark.asyncio
async def test_link_changes_are_audited_oldest_first(make: Any) -> None:
    _, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()["id"]
    await client.delete(f"{_links(project)}/{binding}")
    url = f"/v1/projects/{project}/factory/slack/audit"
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
    make: Any, db_uri: str, features: str, opted_in: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = []
    monkeypatch.setattr(background, "_provider", lambda workspace: entered.append(workspace))
    app, client, project, _ = await make(features, opted_in=opted_in, people=True)
    if not features:
        assert (
            app.state.factory.start_beta_retention(enabled=app.state.factory_background_gate)
            is None
        )
    with _statements([get_or_create_engine(db_uri)]) as statements:
        responses = [
            await _link(client, project),
            await client.get(_links(project)),
            await client.delete(f"{_links(project)}/{uuid.uuid4().hex}"),
            await client.get(f"/v1/projects/{project}/factory/slack/audit"),
        ]
    assert [response.status_code for response in responses] == [404] * 4
    assert not any("beta_factory_" in statement for statement in statements)
    assert "beta" not in app.state.factory._stores
    assert entered == []
