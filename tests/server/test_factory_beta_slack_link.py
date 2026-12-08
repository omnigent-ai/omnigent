"""Slack link and ticket-label journeys guard channel claims, destinations and audit."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import OmnigentError
from omnigent.factory.beta import slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from tests.server.test_factory_beta import ALICE
from tests.server.test_factory_beta import make as beta_make

make = beta_make

CHANNEL = "C0FACTORY"


def _links(project: str) -> str:
    return f"/v1/projects/{project}/slack/links"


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
    """Slack identifiers normalize case and whitespace and reject invalid destinations."""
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
async def test_a_claim_follows_its_link_through_unlink_and_project_delete(
    make: Any, db_uri: str
) -> None:
    """A channel belongs to one project until unlinking or project deletion frees its claim."""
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
    audit = (await client.get(f"/v1/projects/{second}/slack/audit")).json()["data"]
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
@pytest.mark.parametrize(
    "permalink, accepted",
    [
        ("https://example.slack.com/archives/C0FACTORY/p1700000000000100", True),
        ("https://slack.com/archives/C0FACTORY/p1700000000000100", True),
        (
            "https://other.slack.com/archives/C0FACTORY/p1700000000000200"
            "?thread_ts=1700000000.000100&cid=C0FACTORY&tracking=ignored",
            True,
        ),
        ("http://example.slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://example.test/archives/C0FACTORY/p1700000000000100", False),
        ("https://nested.example.slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://user@example.slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://example.slack.com:443/archives/C0FACTORY/p1700000000000100", False),
        ("https://example.slack.com/archives/C0FACTORY/p170000000000010", False),
        ("https://example.slack.com/archives/C0FACTORY", False),
        ("https://example.slack.com/archives/C0FACTORY/p1700000000000100#reply", False),
        (
            "https://example.slack.com/archives/C0FACTORY/p1700000000000100?cid=C0OTHER",
            False,
        ),
        (
            "https://example.slack.com/archives/C0FACTORY/p1700000000000100?thread_ts=bad",
            False,
        ),
        (
            "https://example.slack.com/archives/C0FACTORY/p1700000000000100"
            "?thread_ts=1700000000.000100&thread_ts=1700000000.000200",
            False,
        ),
        (
            "https://example.slack.com/archives/C0FACTORY/p1700000000000100"
            "?thread_ts=1700000000.00010000",
            False,
        ),
        ("https://example.slack.com/archives/C0UNLINKED/p1700000000000100", False),
        ("https://example.slack.com/archives/C0OTHER/p1700000000000100", False),
    ],
)
async def test_ticket_thread_labels_validate_both_writes_against_live_links(
    make: Any, db_uri: str, permalink: str, accepted: bool
) -> None:
    """Real create/edit routes reject forged destinations before saving a durable label."""
    _app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()["id"]
    other = await _project(client, db_uri)
    await _link(client, other, "C0OTHER")
    path = f"/v1/projects/{project}/tickets"
    existing = await client.post(path, json={"title": "Existing Slack request"})
    assert existing.is_success, existing.text
    label = {"key": "slack-thread", "value": permalink}
    for method, url, body in (
        ("POST", path, {"title": "Slack request", "labels": [label]}),
        ("PATCH", f"{path}/{existing.json()['id']}", {"add_labels": [label]}),
    ):
        response = await client.request(method, url, json=body)
        if accepted:
            assert response.is_success, response.text
            assert label in response.json()["labels"]
        else:
            assert response.status_code == 400, response.text
            assert response.json()["error"]["code"] == "invalid_input"
    if accepted:
        assert (await client.delete(f"{_links(project)}/{binding}")).is_success
        refused = await client.patch(
            f"{path}/{existing.json()['id']}", json={"add_labels": [label]}
        )
        assert refused.status_code == 400, refused.text
