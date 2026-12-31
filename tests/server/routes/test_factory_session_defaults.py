"""Guard Manager defaults, revocation, lost updates, and dark-path query boundaries."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements
from tests.server.routes import test_factory_routes
from tests.server.routes.test_factory_routes import (
    ALICE,
    AS_ALICE,
    AS_BOB,
    BOB,
    _from_agent,
    _project,
    _share,
)
from tests.server.test_factory_lifecycle import _PilotOnlyFlags

pytestmark = pytest.mark.asyncio
server = test_factory_routes.server
EXPECTED = {"model": None, "effort": None}
PLACEMENT_EXPECTED = dict.fromkeys(
    ("host_id", "workspace", "use_worktree", "base_branch", "agent_id")
)


async def test_unavailable_defaults_and_private_agent_names(
    server: Any,
    db_uri: str,
    tmp_path: Path,
) -> None:
    # The view must not confuse visibility with usability or expose the owner's private names.
    client, _provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    hosts = HostStore(db_uri)
    app.state.host_store = hosts
    host_id, agent_id = uuid.uuid4().hex, uuid.uuid4().hex
    hosts.upsert_on_connect(host_id, "Owner computer", ALICE)
    agents = SqlAlchemyAgentStore(db_uri)
    location = f"{agent_id}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        location,
        bundle_files(
            {
                "config.yaml": (
                    b"spec_version: 1\nname: private-agent\nexecutor:\n"
                    b"  config:\n    harness: claude-native\n"
                )
            }
        ),
    )
    agents.create_user_agent(agent_id, "Private name", location, owner=ALICE)
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(project_id, user_id=ALICE, config={"host_id": host_id, "agent_id": agent_id})
    url = f"/v1/projects/{project_id}/factory/session-defaults"
    view = (await client.get(url, headers=AS_BOB)).json()
    assert view["host_name"] == "Owner computer" and view["unavailable"] == {}
    assert view["agent_name"] == "The owner's agent" and "Private name" not in str(view)
    # The harness is shown even though the Manager can't list the owner's agent.
    assert view["harness"] == "claude-native"
    assert (await client.get(url, headers=AS_ALICE)).json()["agent_name"] == "Private name"
    hosts.set_offline(host_id)
    assert "offline" in (await client.get(url, headers=AS_BOB)).json()["unavailable"]["host"]
    agents.delete(agent_id)
    view = (await client.get(url, headers=AS_BOB)).json()
    assert "agent" in view["unavailable"]
    projects.update(
        project_id, user_id=ALICE, config={"host_id": uuid.uuid4().hex, "agent_id": agent_id}
    )
    view = (await client.get(url, headers=AS_BOB)).json()
    assert view["host_name"] is None and "host" in view["unavailable"]


@pytest.mark.parametrize("route", ["defaults", "placement"])
@pytest.mark.parametrize(
    ("actor", "get_status", "patch_status"),
    [
        ("owner", 200, 200),
        ("manager", 200, 200),
        ("owner_agent", 200, 403),
        ("manager_agent", 200, 403),
        ("editor", 403, 403),
        ("viewer", 403, 403),
        ("downgraded", 403, 403),
        ("revoked", 404, 404),
        ("unrelated", 404, 404),
        ("capped", 403, 403),
    ],
)
async def test_actor_grid(
    server: Any,
    db_uri: str,
    actor: str,
    get_status: int,
    patch_status: int,
    route: str,
) -> None:
    # The grid guards authorization combinations that cross human, grant, and cap boundaries.
    client, provider, app = await server("factory")
    project_id = await _project(client, db_uri)
    headers = AS_ALICE if actor.startswith("owner") else AS_BOB
    if actor not in ("owner", "owner_agent", "unrelated"):
        level = {"editor": LEVEL_EDIT, "viewer": LEVEL_READ}.get(actor, LEVEL_MANAGE)
        _share(db_uri, project_id, level)
    if actor in ("downgraded", "revoked"):
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None
        if actor == "revoked":
            provider.revoke(project, BOB, actor=ALICE)
        else:
            _share(db_uri, project_id, LEVEL_EDIT)
    if actor.endswith("agent") or actor == "capped":
        headers = _from_agent(db_uri, ALICE if actor == "owner_agent" else BOB)
        if actor == "capped":
            SqlAlchemyConversationStore(db_uri).set_labels(
                headers[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)}
            )
    url = f"/v1/projects/{project_id}/factory/session-defaults"
    method = "PATCH"
    expected = EXPECTED
    changes = {"model": "example-model"}
    editable = ["model", "effort"]
    if route == "placement":
        if actor in ("owner_agent", "manager_agent"):
            get_status = 403
        identity = app.state.factory.identities.create_identity(
            project_id, actor_user_id=ALICE, name="Reviewer"
        )
        url = f"/v1/projects/{project_id}/factory/identities/{identity.id}/placement"
        method, expected, changes, editable = (
            "PUT",
            PLACEMENT_EXPECTED,
            {"placement": {"from": "project"}},
            ["placement", "agent"],
        )
    view = await client.get(url, headers=headers)
    assert view.status_code == get_status, view.text
    if get_status == 200:
        assert view.json()["can_edit"] == ([] if actor.endswith("agent") else editable)
    write = await client.request(
        method, url, json={**changes, "expected": expected}, headers=headers
    )
    assert write.status_code == patch_status, write.text
    if patch_status == 200:
        assert write.json() == (
            {"model": "example-model", "effort": None}
            if route == "defaults"
            else PLACEMENT_EXPECTED
        )
    forbidden_key = await client.request(
        method, url, json={"workspace": "/not-allowed", "expected": expected}, headers=headers
    )
    assert forbidden_key.status_code == (422 if patch_status == 200 else patch_status)


async def test_allowlist_atomic_writes_and_legacy_routes(server: Any, db_uri: str) -> None:
    # Real concurrent requests guard lost updates and accidental replacement of owner-only config.
    client, _provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    original = {
        "host_type": "managed",
        "workspace": "/example",
        "use_worktree": True,
        "base_branch": "main",
        "integration_secret": "not-in-the-view",
    }
    projects.update(project_id, user_id=ALICE, config=original)
    _share(db_uri, project_id, LEVEL_MANAGE)
    old_url = f"/v1/projects/{project_id}"
    url = f"{old_url}/factory/session-defaults"
    old_views = [
        (await client.get(old_url, headers=headers)).content for headers in (AS_ALICE, AS_BOB)
    ]
    view = (await client.get(url, headers=AS_BOB)).json()
    assert set(view) == {
        "host_type",
        "host_id",
        "host_name",
        "workspace",
        "use_worktree",
        "base_branch",
        "agent_id",
        "agent_name",
        "harness",
        "model",
        "effort",
        "can_edit",
        "unavailable",
    }
    assert "not-in-the-view" not in str(view)
    for headers, old_view in zip((AS_ALICE, AS_BOB), old_views, strict=True):
        assert (await client.get(old_url, headers=headers)).content == old_view
    assert (
        await client.patch(old_url, json={"config": {"model": "forbidden"}}, headers=AS_BOB)
    ).status_code == 404
    for key in (
        "host_type",
        "host_id",
        "workspace",
        "use_worktree",
        "base_branch",
        "agent_id",
        "factory",
    ):
        for headers in (AS_ALICE, AS_BOB):
            rejected = await client.patch(
                url, json={key: None, "expected": EXPECTED}, headers=headers
            )
            assert rejected.status_code == 422, rejected.text
    nested = await client.patch(
        url, json={"expected": {**EXPECTED, "workspace": "bad"}}, headers=AS_BOB
    )
    assert nested.status_code == 422
    for change in ({"model": "--bad"}, {"effort": "not-an-effort"}):
        invalid = await client.patch(url, json={**change, "expected": EXPECTED}, headers=AS_BOB)
        assert invalid.status_code == 400, invalid.text
    responses = await asyncio.gather(
        *[
            client.patch(
                url, json={"model": model, "effort": "high", "expected": EXPECTED}, headers=headers
            )
            for model, headers in (("first-model", AS_ALICE), ("second-model", AS_BOB))
        ]
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    current = next(response.json() for response in responses if response.status_code == 200)
    assert next(response.json() for response in responses if response.status_code == 409) == {
        "current": current
    }
    stored = projects.get(project_id, user_id=ALICE)
    assert stored is not None
    assert {
        key: value
        for key, value in stored.config.items()
        if key not in ("factory", "model", "effort")
    } == original
    assert {key: stored.config[key] for key in current} == current
    cleared = await client.patch(url, json={"model": None, "expected": current}, headers=AS_BOB)
    assert cleared.json() == {"model": None, "effort": "high"}


@pytest.mark.parametrize("level", [None, LEVEL_READ, LEVEL_EDIT])
async def test_access_changes_between_read_and_write(
    server: Any,
    db_uri: str,
    level: int | None,
) -> None:
    # A read must not act as a cached authorization token for a later write.
    client, provider, _app = await server("factory")
    project_id = await _project(client, db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    url = f"/v1/projects/{project_id}/factory/session-defaults"
    assert (await client.get(url, headers=AS_BOB)).status_code == 200
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    if level is None:
        provider.revoke(project, BOB, actor=ALICE)
    else:
        _share(db_uri, project_id, level)
    for method in ("GET", "PATCH"):
        response = await client.request(
            method,
            url,
            headers=AS_BOB,
            **({"json": {"effort": "high", "expected": EXPECTED}} if method == "PATCH" else {}),
        )
        assert response.status_code == (404 if level is None else 403)


@pytest.mark.parametrize("route", ["session-defaults", "identities/missing/placement"])
@pytest.mark.parametrize(
    "features,opted_in", [("", True), ("factory", False), ("owner-off", True)]
)
async def test_off_path_stops_at_the_existing_gate(
    server: Any,
    db_uri: str,
    features: str,
    opted_in: bool,
    route: str,
) -> None:
    # Statement recording detects leaks past a disabled Factory gate, not just 404s.
    client, _provider, _app = await server(
        _PilotOnlyFlags() if features == "owner-off" else features
    )
    project_id = await _project(client, db_uri, opted_in=opted_in)
    url = f"/v1/projects/{project_id}/factory/{route}"
    with recorded_statements(db_uri) as gate_statements:
        assert (
            await client.get(f"/v1/projects/{project_id}/factory", headers=AS_ALICE)
        ).status_code == 404
    with recorded_statements(db_uri) as statements:
        for method in ("GET", "PUT" if route.endswith("placement") else "PATCH"):
            response = await client.request(
                method,
                url,
                headers=AS_ALICE,
                **(
                    {"json": {"model": "example-model", "expected": EXPECTED}}
                    if method == "PATCH"
                    else {}
                ),
            )
            assert response.status_code == 404, response.text
    if not features:
        assert statements == []
    else:
        assert statements == gate_statements * 2
