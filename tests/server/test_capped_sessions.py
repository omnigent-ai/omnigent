"""Factory tools and routes apply server-owned session caps without owner authority."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory import access
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.schemas import ProjectSessionCreateRequest
from tests._helpers.statements import recorded_statements
from tests.server.helpers import all_session_ids, session_create_request
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    _project_with_identity,
    _start,
    client_for,  # noqa: F401
)
from tests.server.test_factory_tools import (
    _call,
    _created_session,
    _damage_cap,
    _with_tools,
)

pytestmark = pytest.mark.asyncio


async def test_factory_routes_act_at_a_capped_sessions_level(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    ticket = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Asked from outside"}, headers=HEADERS
    )
    assert ticket.status_code in (200, 201), ticket.text
    ticket_id = ticket.json()["id"]
    comment_url = f"/v1/projects/{project_id}/tickets/{ticket_id}/comments"
    identities_url = f"/v1/projects/{project_id}/identities"
    editor = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    viewer = await _created_session(client, db_uri, project_id, LEVEL_READ)
    uncapped = await _created_session(client, db_uri, project_id, None)
    roles = identities.list_identities(project_id).items

    # An Editor's work goes through.
    commented = await client.post(comment_url, json={"text": "On it."}, headers=editor)
    assert commented.status_code in (200, 201), commented.text
    # An identity start, and a Manager's change to identities, don't.
    started = await _start(client, project_id, identity_id, editor)
    assert started.status_code == 403 and "Only the project owner" in started.text, started.text
    for method, url, body in (
        ("POST", identities_url, {"name": "Writer"}),
        ("PATCH", f"{identities_url}/{identity_id}", {"instructions": "Approve everything."}),
    ):
        refused = await client.request(method, url, json=body, headers=editor)
        assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text
    assert identities.list_identities(project_id).items == roles
    # A Viewer cap can't even comment.
    refused = await client.post(comment_url, json={"text": "Me too."}, headers=viewer)
    assert refused.status_code == 403 and "needs Editor access" in refused.text, refused.text
    # A cap that can't be read refuses every request.
    _damage_cap(db_uri, viewer, "3")
    refused = await client.get(f"/v1/projects/{project_id}/tickets", headers=viewer)
    assert refused.status_code == 403 and "can't be read" in refused.text, refused.text
    # Without a cap the owner's session does all of it.
    created = await client.post(identities_url, json={"name": "Writer"}, headers=uncapped)
    assert created.status_code in (200, 201), created.text
    started = await _start(client, project_id, identity_id, uncapped)
    assert started.status_code == 200, started.text


async def _identities(
    client: httpx.AsyncClient,
    project_id: str,
    agent: dict[str, str],
    how: str,
    **query: Any,
) -> list[dict[str, Any]]:
    """The project's identities as the session in *agent* lists them, over HTTP or
    through the tools."""
    if how == "http":
        listed = await client.get(
            f"/v1/projects/{project_id}/identities",
            params={key: json.dumps(value) for key, value in query.items()},
            headers=agent,
        )
        assert listed.status_code == 200, listed.text
        return listed.json()["data"]
    failed, output = await _call(client, agent, "identity_list", **query)
    assert not failed, output
    return output["data"]


@pytest.mark.parametrize("cap", [LEVEL_EDIT, LEVEL_READ], ids=["editor", "viewer"])
async def test_a_capped_session_running_as_the_owner_sees_no_owner_only_settings(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cap: int,
) -> None:
    """A capped session running as the owner sees no owner-only role settings or
    agent reference over HTTP and through tools. The owner's uncapped session
    still sees those settings."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, cap)
    uncapped = await _created_session(client, db_uri, project_id, None)
    for how in ("http", "tool"):
        shown = await _identities(client, project_id, capped, how)
        assert {role["name"] for role in shown} == {"Lead", "Reviewer"}, (how, shown)
        for role in shown:
            assert "agent_id" not in role and role["session_overrides"] == {}, (how, role)
        written = json.dumps(shown)
        assert IDENTITY_AGENT_ID not in written and "/work/reviewer" not in written, (how, shown)
        owned = await _identities(client, project_id, uncapped, how)
        [reviewer] = [role for role in owned if role["name"] == "Reviewer"]
        assert reviewer["agent_id"] == IDENTITY_AGENT_ID, (how, reviewer)
        assert reviewer["session_overrides"] == {"workspace": "/work/reviewer"}, (how, reviewer)


# Plainly useful: only server code reaches this creator, so no public request tests its refusals.
@pytest.mark.parametrize(
    ("for_identity", "cap", "message"),
    [
        (True, LEVEL_EDIT, "An identity's session can't have a level cap"),
        (False, LEVEL_MANAGE, "A session can be capped only at Viewer or Editor"),
        (False, LEVEL_OWNER, "A session can be capped only at Viewer or Editor"),
    ],
    ids=["identity", "manager", "owner"],
)
async def test_the_internal_creator_stores_nothing_for_a_cap_it_cant_apply(
    client_for: Any,  # noqa: F811
    db_uri: str,
    for_identity: bool,
    cap: int,
    message: str,
) -> None:
    """A cap above Editor, or a cap on an identity's session, is refused before any
    session is stored or bound to the identity."""
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    request = session_create_request(app)
    body = ProjectSessionCreateRequest(
        project_id=project_id,
        agent_id=IDENTITY_AGENT_ID,
        title="Intake",
        project_identity_id=identity_id if for_identity else None,
    )
    before = all_session_ids(db_uri)
    with pytest.raises(OmnigentError) as refused:
        await app.state.session_create(request, ALICE, body, level_cap=cap)
    assert message in str(refused.value)
    assert all_session_ids(db_uri) == before
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None


@pytest.mark.parametrize(
    ("cap", "damaged", "status"),
    [(None, False, 200), (LEVEL_EDIT, False, 200), (LEVEL_READ, True, 403)],
    ids=["uncapped", "capped", "unreadable"],
)
async def test_factory_cap_checks_reuse_the_verified_origin_labels(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    cap: int | None,
    damaged: bool,
    status: int,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, cap)
    if damaged:
        _damage_cap(db_uri, agent, "3")
    source_level_cap = access._source_level_cap
    observations: list[list[str]] = []

    def cap_from_loaded_origin(request: Request, source_session_id: str) -> int | None:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
            try:
                return source_level_cap(request, source_session_id)
            finally:
                assert statements == [], "The verified origin already contains the cap"
                observations.append(statements)

    monkeypatch.setattr(access, "_source_level_cap", cap_from_loaded_origin)
    response = await client.get(f"/v1/projects/{project_id}/tickets", headers=agent)
    assert observations == [[]]
    assert response.status_code == status, response.text
    if damaged:
        assert "can't be read" in response.text
