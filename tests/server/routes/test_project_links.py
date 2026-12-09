"""Links to things kept elsewhere, such as a shared doc, saved as project artifacts."""

from __future__ import annotations

import json
from urllib.parse import urljoin

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.project_tickets import execute_ticket_tool
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_project_file_comments import _agent_session
from tests.server.routes.test_project_file_comments import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

DOC = "https://Docs.Example.com/document/d/abc123/edit"


@pytest.mark.asyncio
async def test_an_agent_saves_a_link_for_its_ticket(multi_user_app, multi_user_client, db_uri):
    client = multi_user_client
    project_id = (
        await client.post("/v1/projects", json={"name": "Guides"}, headers=_as_user(ALICE))
    ).json()["id"]
    ticket = (
        await client.post(
            f"/v1/projects/{project_id}/tickets",
            json={"title": "Write the guide"},
            headers=_as_user(ALICE),
        )
    ).json()
    session_id = _agent_session(db_uri, project_id)
    runner = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=multi_user_app),
        base_url="http://test",
        headers={**_as_user(ALICE), **_bind_runner(db_uri, session_id)},
    )

    async def save(**arguments) -> dict:
        return json.loads(
            await execute_ticket_tool("sys_project_link_save", arguments, runner, session_id)
        )

    saved = await save(url=DOC, title="Guide draft", ticket_id=f"T-{ticket['number']}")
    link = saved["artifact"]
    assert (link["kind"], link["title"], link["bytes"]) == ("link", "Guide draft", 0)
    assert link["link_url"] == "https://docs.example.com/document/d/abc123/edit"
    assert (link["ticket_id"], link["in_project"], link["source_session_id"]) == (
        ticket["id"],
        False,
        session_id,
    )
    outputs = (
        await client.get(
            f"/v1/projects/{project_id}/tickets/{ticket['id']}/events",
            params={"kind": "output"},
            headers=_as_user(ALICE),
        )
    ).json()["data"]
    assert [event["payload"] for event in outputs] == [{"type": "artifact", "url": link["url"]}]

    # Its content is the address as plain text, which file viewers can show.
    content = await client.get(link["url"], headers=_as_user(ALICE))
    assert (content.status_code, content.text) == (200, link["link_url"] + "\n")
    assert content.headers["content-type"].startswith("text/plain")
    listed = (
        await client.get(
            f"/v1/projects/{project_id}/files", params={"kind": "link"}, headers=_as_user(ALICE)
        )
    ).json()["data"]
    assert [row["id"] for row in listed] == [link["id"]]

    # A new address keeps the link's ID, bumps its revision and changes what it serves.
    moved = (await save(url="https://wiki.example.com/pages/42", replace_id=link["id"]))[
        "artifact"
    ]
    assert (moved["id"], moved["revision"], moved["title"]) == (link["id"], 2, "Guide draft")
    assert moved["link_url"] == "https://wiki.example.com/pages/42"
    refreshed = await client.get(
        link["url"], headers={**_as_user(ALICE), "If-None-Match": content.headers["etag"]}
    )
    assert (refreshed.status_code, refreshed.text) == (200, moved["link_url"] + "\n")
    await runner.aclose()


@pytest.mark.asyncio
async def test_people_keep_links_in_files_and_only_web_links_are_accepted(multi_user_client):
    client = multi_user_client
    project_id = (
        await client.post("/v1/projects", json={"name": "Docs"}, headers=_as_user(ALICE))
    ).json()["id"]
    links = f"/v1/projects/{project_id}/files/links"

    top = await client.post(links, json={"url": DOC}, headers=_as_user(ALICE))
    assert top.status_code == 201
    # With no title it's named after its site, and with no ticket it's in Files.
    assert (top.json()["title"], top.json()["in_project"], top.json()["folder"]) == (
        "docs.example.com",
        True,
        "",
    )
    filed = await client.post(
        links,
        json={"url": "https://app.example.com/", "title": "Usage app", "folder": "apps"},
        headers=_as_user(ALICE),
    )
    again = await client.post(
        links,
        json={"url": "https://app.example.com/v2", "title": "Usage app", "folder": "apps"},
        headers=_as_user(ALICE),
    )
    assert (filed.json()["folder"], filed.json()["filename"]) == ("apps", "Usage app")
    assert again.json()["filename"] == "Usage app (2)"
    library = (
        await client.get(
            f"/v1/projects/{project_id}/files",
            params={"scope": "project"},
            headers=_as_user(ALICE),
        )
    ).json()
    assert library["folders"] == ["apps"]
    assert {row["id"] for row in library["data"]} == {
        top.json()["id"],
        filed.json()["id"],
        again.json()["id"],
    }

    for unsafe in (
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "ftp://files.example.com/guide",
        "https://user:secret@docs.example.com/guide",
        "https://docs.example.com/a guide",
        "https://docs.example.com/a\x00guide",
        "https://docs.example.com/a\u200bguide",
        "/v1/projects/elsewhere",
    ):
        refused = await client.post(links, json={"url": unsafe}, headers=_as_user(ALICE))
        assert refused.status_code == 400, unsafe

    # Deleting a link removes it; it has no stored bytes to clean up.
    deleted = await client.delete(
        f"/v1/projects/{project_id}/files/{top.json()['id']}", headers=_as_user(ALICE)
    )
    assert deleted.status_code == 204
    gone = await client.get(top.json()["url"], headers=_as_user(ALICE))
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_an_agent_cant_repoint_a_persons_link_or_a_file(
    multi_user_app, multi_user_client, db_uri
):
    client = multi_user_client
    project_id = (
        await client.post("/v1/projects", json={"name": "Shared"}, headers=_as_user(ALICE))
    ).json()["id"]
    links = f"/v1/projects/{project_id}/files/links"
    persons = (await client.post(links, json={"url": DOC}, headers=_as_user(ALICE))).json()
    session_id = _agent_session(db_uri, project_id)
    as_agent = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, session_id),
        ORCHESTRATION_SOURCE_HEADER: session_id,
    }
    refused = await client.post(
        links,
        json={"url": "https://elsewhere.example.com/", "replace_id": persons["id"]},
        headers=as_agent,
    )
    assert refused.status_code == 403
    assert "a person" in refused.json()["error"]["message"]

    uploaded = (
        await client.post(
            f"/v1/projects/{project_id}/files",
            files={"file": ("plan.md", b"# Plan\n", "text/markdown")},
            headers=_as_user(ALICE),
        )
    ).json()
    not_a_link = await client.post(
        links,
        json={"url": "https://elsewhere.example.com/", "replace_id": uploaded["id"]},
        headers=_as_user(ALICE),
    )
    assert not_a_link.status_code == 400
    # And a file upload can't overwrite a link.
    over_link = await client.post(
        f"/v1/projects/{project_id}/files",
        files={"file": ("plan.md", b"x\n", "text/markdown")},
        data={"replace_id": persons["id"]},
        headers=_as_user(ALICE),
    )
    assert over_link.status_code == 400


async def test_a_browser_opening_a_files_raw_address_lands_on_it_in_the_app(multi_user_client):
    client = multi_user_client
    project_id = (
        await client.post("/v1/projects", json={"name": "Shared"}, headers=_as_user(ALICE))
    ).json()["id"]
    saved = (
        await client.post(
            f"/v1/projects/{project_id}/files/links", json={"url": DOC}, headers=_as_user(ALICE)
        )
    ).json()
    page = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
    opened = await client.get(saved["url"], headers={**_as_user(ALICE), **page})
    assert opened.status_code == 303
    app_page = f"/projects/{project_id}?artifact={saved['id']}"
    # Relative, so it stays under whatever base path the app is served from.
    for base in ("", "/proxy/6767"):
        assert urljoin(
            f"https://app.example.com{base}{saved['url']}", opened.headers["location"]
        ) == (f"https://app.example.com{base}{app_page}")
    # The redirect names only what the address did; the app checks access and shows its
    # own message, while a non-member's fetch is still refused.
    stranger = await client.get(saved["url"], headers={**_as_user(BOB), **page})
    assert (stranger.status_code, stranger.headers["location"]) == (
        303,
        opened.headers["location"],
    )
    assert (await client.get(saved["url"], headers=_as_user(BOB))).status_code == 404
    # Downloads, images and the app's own reads keep the bytes.
    for params, headers in (
        ({"raw": "1"}, page),
        ({}, {"Sec-Fetch-Dest": "image", "Sec-Fetch-Mode": "no-cors"}),
        ({}, {"Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors"}),
        ({}, {}),
    ):
        served = await client.get(
            saved["url"], params=params, headers={**_as_user(ALICE), **headers}
        )
        assert (served.status_code, served.text) == (200, f"{saved['link_url']}\n"), (
            params,
            headers,
        )
