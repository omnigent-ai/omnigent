"""Factory's identity routes: who may do what, agents, renames, retiring and the router."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import (
    OWNER_ONLY_OVERRIDE_KEYS,
    REVIEWER_SETTING,
    SESSION_OVERRIDE_KEYS,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests.server.routes.test_factory_routes import (
    ALICE,
    AS_ALICE,
    AS_BOB,
    BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.test_factory_access import _app

pytestmark = pytest.mark.asyncio
LEAD = "orchestrator"


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client, the app, and Alice's project with Factory on."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, app, await _project(client, db_uri)
    app.state.factory.close()


def _url(project_id: str, suffix: str = "") -> str:
    return f"/v1/projects/{project_id}/identities{suffix}"


def _router_url(project_id: str) -> str:
    return f"/v1/projects/{project_id}/factory/router"


#: Overrides that pick where and how a session runs with the owner's credentials, which
#: joined the owner-only set, each with two values it accepts.
LAUNCH_OVERRIDES: dict[str, tuple[Any, Any]] = {
    "host_id": ("host-1", "host-2"),
    "workspace": ("/work/pm", "/work/qa"),
    "base_branch": ("main", "release"),
    "use_worktree": (True, False),
    "mcp_services": (["docs"], ["search"]),
}
#: Overrides a Manager still sets.
MANAGER_OVERRIDES: dict[str, Any] = {
    "model": "m2",
    "effort": "low",
    "cost_control": {"max_usd": 5},
    "subagent_routing": {"default": "m1"},
}


async def _create(client: httpx.AsyncClient, project_id: str, name: str, **body: Any) -> str:
    created = await client.post(_url(project_id), json={"name": name, **body}, headers=AS_ALICE)
    assert created.status_code == 200, created.text
    return created.json()["id"]


@pytest.mark.parametrize("level", [None, LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE])
async def test_each_identity_action_takes_its_level_and_owner_rules_take_the_owner(
    board: Any, db_uri: str, level: int | None
) -> None:
    client, _, project_id = board
    if level is None:
        assert (await client.get(_url(project_id), headers=AS_BOB)).status_code == 404
        return
    _share(db_uri, project_id, level)
    listing = (await client.get(_url(project_id), headers=AS_BOB)).json()
    assert [entry["id"] for entry in listing["data"]] == [LEAD]
    assert listing["router_identity_id"] == LEAD and listing["data"][0]["is_lead"]
    manager = level == LEVEL_MANAGE
    body = {"name": "PM", "session_overrides": {"model": "m1", "effort": "high"}}
    created = await client.post(_url(project_id), json=body, headers=AS_BOB)
    assert created.status_code == (200 if manager else 403), created.text
    pm = created.json()["id"] if manager else await _create(client, project_id, **body)
    edited = await client.patch(
        _url(project_id, f"/{pm}"),
        json={"instructions": "Own the roadmap.", "session_overrides": {"model": "m2"}},
        headers=AS_BOB,
    )
    assert edited.status_code == (200 if manager else 403), edited.text
    # Owner-only rules check projects.user_id, so they hold at every level, MANAGE too.
    for method, suffix, payload in (
        ("PATCH", f"/{pm}", {"agent_id": uuid.uuid4().hex, "session_overrides": {"model": "m2"}}),
        ("PATCH", f"/{pm}", {"session_overrides": {"permission_mode": "plan"}}),
    ):
        refused = await client.request(
            method, _url(project_id, suffix), json=payload, headers=AS_BOB
        )
        assert refused.status_code == 403, (method, suffix, refused.text)
    for method, suffix, payload in (
        ("PATCH", f"/{LEAD}", {"instructions": "Run the board."}),
        ("POST", f"/{pm}/retire", {"reason": "Done"}),
        ("POST", f"/{pm}/restore", None),
        ("POST", f"/{LEAD}/restore", None),
    ):
        response = await client.request(
            method, _url(project_id, suffix), json=payload, headers=AS_BOB
        )
        assert response.status_code == (200 if manager else 403), (method, suffix, response.text)
    routed = await client.put(_router_url(project_id), json={"identity_id": pm}, headers=AS_BOB)
    assert routed.status_code == (200 if manager else 403), routed.text
    viewed = (await client.get(_url(project_id, f"/{pm}"), headers=AS_BOB)).json()
    assert viewed["retired"] is None and viewed["router"] == manager
    deleted = await client.delete(_url(project_id, f"/{pm}"), headers=AS_BOB)
    assert deleted.status_code == (200 if manager else 403), deleted.text


def _server_agent(db_uri: str, tmp_path: Path) -> str:
    """A server agent with a real bundle, which any identity may run."""
    agent_id = uuid.uuid4().hex
    spec = b"spec_version: 1\nname: role-agent\nexecutor:\n  config:\n    harness: claude-sdk\n"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        f"{agent_id}/bundle", bundle_files({"config.yaml": spec})
    )
    SqlAlchemyAgentStore(db_uri).create(agent_id, "role-agent", f"{agent_id}/bundle")
    return agent_id


async def test_a_rename_keeps_the_id_and_names_stay_unique(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    client, _, project_id = board
    pm, qa = await _create(client, project_id, "PM"), await _create(client, project_id, "QA")
    renamed = await client.patch(
        _url(project_id, f"/{pm}"), json={"name": "Product"}, headers=AS_ALICE
    )
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["id"], renamed.json()["name"]) == (pm, "Product")
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, pm)
    assert stored is not None and stored.name == "Product"
    taken = await client.patch(
        _url(project_id, f"/{qa}"), json={"name": "  product "}, headers=AS_ALICE
    )
    assert taken.status_code == 409
    again = await client.post(_url(project_id), json={"name": "PRODUCT"}, headers=AS_ALICE)
    assert again.status_code == 409
    lead = await client.patch(
        _url(project_id, f"/{LEAD}"), json={"name": "Boss"}, headers=AS_ALICE
    )
    assert lead.status_code == 400

    # The owner writes the Lead's charter and the overrides that run as the owner.
    charter = await client.patch(
        _url(project_id, f"/{LEAD}"), json={"instructions": "Run the board."}, headers=AS_ALICE
    )
    assert charter.status_code == 200 and charter.json()["instructions"] == "Run the board."
    chosen_agent = _server_agent(db_uri, tmp_path)
    picked = {
        "harness": "codex",
        "permission_mode": "plan",
    }
    owned = await client.patch(
        _url(project_id, f"/{pm}"),
        json={"agent_id": chosen_agent, "session_overrides": picked},
        headers=AS_ALICE,
    )
    assert owned.status_code == 200 and owned.json()["session_overrides"] == picked
    assert owned.json()["agent_id"] == chosen_agent
    bypass = {"permission_mode": "bypassPermissions"}
    refused = await client.patch(
        _url(project_id, f"/{pm}"), json={"session_overrides": bypass}, headers=AS_ALICE
    )
    assert refused.status_code == 400
    oversized = await client.post(
        _url(project_id), json={"name": "Docs", "instructions": "é" * 4_001}, headers=AS_ALICE
    )
    assert oversized.status_code == 400
    assert "project-specific instructions" in oversized.json()["error"]["message"]


async def test_agents_edit_only_what_an_agent_made_and_never_act_for_the_owner_in_person(
    board: Any, db_uri: str
) -> None:
    client, _, project_id = board
    owners = await _create(client, project_id, "Reviewer")
    agent = _from_agent(db_uri, ALICE)
    made = await client.post(_url(project_id), json={"name": "Helper"}, headers=agent)
    assert made.status_code == 200, made.text
    helper = made.json()
    assert helper["created_by_session_id"] == agent[ORCHESTRATION_SOURCE_HEADER]
    edited = await client.patch(
        _url(project_id, f"/{helper['id']}"), json={"instructions": "Help."}, headers=agent
    )
    assert edited.status_code == 200, edited.text
    # The charter and owner-only overrides refuse a verified agent and an unnamed one.
    token_only = _token_only(ALICE)
    picked = {"name": "Picked", "session_overrides": {"harness": "codex"}}
    spoofed = {**AS_ALICE, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    for headers in (agent, token_only):
        for suffix, payload in (
            (f"/{owners}", {"instructions": "x"}),
            (f"/{LEAD}", {"instructions": "x"}),
            (f"/{helper['id']}", {"session_overrides": {"permission_mode": "plan"}}),
        ):
            refused = await client.patch(_url(project_id, suffix), json=payload, headers=headers)
            assert refused.status_code == 403, (suffix, refused.text)
    for headers in (agent, token_only, spoofed):
        refused = await client.post(_url(project_id), json=picked, headers=headers)
        assert refused.status_code == 403, refused.text

    # Retiring, restoring and the router require a person, never an agent.
    for headers in (agent, token_only):
        for method, url, payload in (
            ("POST", _url(project_id, f"/{helper['id']}/retire"), {"reason": "Done"}),
            ("POST", _url(project_id, f"/{helper['id']}/restore"), None),
            ("PUT", _router_url(project_id), {"identity_id": helper["id"]}),
        ):
            refused = await client.request(method, url, json=payload, headers=headers)
            assert refused.status_code == 403, (url, refused.text)
    # Deleting does too, even an identity an agent made.
    for headers in (agent, token_only, spoofed):
        for identity_id in (owners, helper["id"]):
            deleted = await client.delete(_url(project_id, f"/{identity_id}"), headers=headers)
            assert deleted.status_code == 403, (identity_id, deleted.text)
    deleted = await client.delete(_url(project_id, f"/{helper['id']}"), headers=AS_ALICE)
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def _choose_reviewer(
    db_uri: str, project_id: str, identity_id: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name the project's Reviewer, or none, as a server that has one stores it."""
    with monkeypatch.context() as patch:
        known = project_settings.SETTINGS_KEYS | {REVIEWER_SETTING}
        patch.setattr(project_settings, "SETTINGS_KEYS", known)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={REVIEWER_SETTING: identity_id}
        )


def _edits(name: str) -> list[dict[str, Any]]:
    """One edit of each field a Manager may change, renaming the identity to *name*."""
    overrides = [{"session_overrides": {key: value}} for key, value in MANAGER_OVERRIDES.items()]
    return [{"name": name}, {"instructions": f"{name}'s job."}, *overrides]


def _launch_edits() -> list[dict[str, Any]]:
    """One edit of each owner-only launch override."""
    return [{"session_overrides": {key: value}} for key, (value, _) in LAUNCH_OVERRIDES.items()]


async def test_managers_in_person_edit_the_lead_router_and_reviewer(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, project_id = board
    assert set(MANAGER_OVERRIDES) == SESSION_OVERRIDE_KEYS - OWNER_ONLY_OVERRIDE_KEYS
    assert set(LAUNCH_OVERRIDES) <= OWNER_ONLY_OVERRIDE_KEYS
    _share(db_uri, project_id, LEVEL_MANAGE)
    agent = _from_agent(db_uri, ALICE)
    # Agent-made, so without the protection an agent could edit them too.
    router, reviewer, plain = [
        (await client.post(_url(project_id), json={"name": name}, headers=agent)).json()["id"]
        for name in ("Router", "Reviewer", "Plain")
    ]
    chosen = await client.put(
        _router_url(project_id), json={"identity_id": router}, headers=AS_ALICE
    )
    assert chosen.status_code == 200, chosen.text
    _choose_reviewer(db_uri, project_id, reviewer, monkeypatch)

    for identity_id in (LEAD, router, reviewer):
        for edit in _edits(f"Renamed {identity_id[:8]}"):
            refused = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=agent
            )
            assert refused.status_code == 403, (identity_id, edit, refused.text)
            assert "in person" in refused.text
            managed = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=AS_BOB
            )
            expected = 400 if identity_id == LEAD and "name" in edit else 200
            assert managed.status_code == expected, (identity_id, edit, managed.text)
        for edit in _launch_edits():
            for headers in (AS_BOB, agent):
                refused = await client.patch(
                    _url(project_id, f"/{identity_id}"), json=edit, headers=headers
                )
                assert refused.status_code == 403, (identity_id, edit, refused.text)
            owned = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=AS_ALICE
            )
            assert owned.status_code == 200, (identity_id, edit, owned.text)

    # Any other identity keeps the usual levels: a Manager edits every field, an agent
    # the identities agents made, and owner-only overrides stay the owner's.
    for headers, name in ((AS_BOB, "Plain by Bob"), (agent, "Plain by an agent")):
        for edit in _edits(name):
            edited = await client.patch(_url(project_id, f"/{plain}"), json=edit, headers=headers)
            assert edited.status_code == 200, (edit, edited.text)
        owner_only = {"session_overrides": {"permission_mode": "plan"}}
        refused = await client.patch(
            _url(project_id, f"/{plain}"), json=owner_only, headers=headers
        )
        assert refused.status_code == 403, refused.text

    # Agent protection follows the settings: once no longer chosen, agents edit them again.
    unset = await client.put(_router_url(project_id), json={"identity_id": None}, headers=AS_ALICE)
    assert unset.status_code == 200, unset.text
    _choose_reviewer(db_uri, project_id, None, monkeypatch)
    for identity_id in (router, reviewer):
        edited = await client.patch(
            _url(project_id, f"/{identity_id}"), json={"instructions": "Again."}, headers=agent
        )
        assert edited.status_code == 200, edited.text

    deleted_lead = await client.delete(_url(project_id, f"/{LEAD}"), headers=AS_ALICE)
    assert deleted_lead.status_code == 409, deleted_lead.text
    listing = await client.get(_url(project_id), headers=AS_ALICE)
    assert listing.status_code == 200, listing.text
    assert listing.json()["router_identity_id"] == LEAD

    # A Manager deletes, but an agent cannot.
    refused = await client.delete(_url(project_id, f"/{plain}"), headers=agent)
    assert refused.status_code == 403, refused.text
    deleted = await client.delete(_url(project_id, f"/{plain}"), headers=AS_BOB)
    assert deleted.status_code == 200, deleted.text


async def test_retired_identities_start_no_sessions_and_the_router_has_a_default(
    board: Any, db_uri: str
) -> None:
    client, app, project_id = board
    pm, qa = await _create(client, project_id, "PM"), await _create(client, project_id, "QA")
    routed = await client.put(_router_url(project_id), json={"identity_id": qa}, headers=AS_ALICE)
    assert routed.status_code == 200 and routed.json() == {
        "object": "project.router",
        "identity_id": qa,
        "chosen": True,
    }
    retire = {"reason": "Shipped"}
    busy = await client.post(_url(project_id, f"/{qa}/retire"), json=retire, headers=AS_ALICE)
    assert busy.status_code == 409
    lead = await client.post(_url(project_id, f"/{LEAD}/retire"), json=retire, headers=AS_ALICE)
    assert lead.status_code == 400
    retired = await client.post(_url(project_id, f"/{pm}/retire"), json=retire, headers=AS_ALICE)
    assert retired.status_code == 200 and retired.json()["retired"]["reason"] == "Shipped"
    to_retired = await client.put(
        _router_url(project_id), json={"identity_id": pm}, headers=AS_ALICE
    )
    assert to_retired.status_code == 400
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    with pytest.raises(OmnigentError) as caught:
        app.state.factory.identity_session_fields(project, pm, explicit=())
    assert caught.value.code == ErrorCode.INVALID_INPUT
    restored = await client.post(_url(project_id, f"/{pm}/restore"), headers=AS_ALICE)
    assert restored.status_code == 200 and restored.json()["retired"] is None

    # Deleting the router returns routing to the retained Lead.
    assert (await client.delete(_url(project_id, f"/{qa}"), headers=AS_ALICE)).status_code == 200
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["router_identity_id"] == LEAD
    refused = await client.delete(_url(project_id, f"/{LEAD}"), headers=AS_ALICE)
    assert refused.status_code == 409, refused.text
    listing = await client.get(_url(project_id), headers=AS_ALICE)
    assert listing.status_code == 200, listing.text
    assert listing.json()["router_identity_id"] == LEAD
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None and app.state.factory.project_active(project)
    default = await client.put(
        _router_url(project_id), json={"identity_id": None}, headers=AS_ALICE
    )
    assert default.status_code == 200 and default.json()["identity_id"] == LEAD
    unknown = {"identity_id": uuid.uuid4().hex}
    assert (
        await client.put(_router_url(project_id), json=unknown, headers=AS_ALICE)
    ).status_code == 404
    pages = await client.get(_url(project_id), params={"limit": 1}, headers=AS_ALICE)
    assert pages.json()["next_cursor"] and pages.json()["router_identity_id"] == LEAD


async def test_only_the_owner_in_person_chooses_the_reviewer(board: Any, db_uri: str) -> None:
    client, _app, project_id = board
    url = f"/v1/projects/{project_id}/factory/reviewer"
    checker = await _create(client, project_id, "Checker")
    other = await _create(client, project_id, "Other")
    _share(db_uri, project_id, LEVEL_MANAGE)
    for headers in (AS_BOB, _from_agent(db_uri, ALICE), _token_only(ALICE)):
        refused = await client.put(url, json={"identity_id": checker}, headers=headers)
        assert refused.status_code == 403, refused.text
    chosen = await client.put(url, json={"identity_id": checker}, headers=AS_ALICE)
    assert chosen.status_code == 200
    assert chosen.json() == {"object": "project.reviewer", "identity_id": checker}
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_id"] == checker
    assert [entry["reviewer"] for entry in listing["data"] if entry["id"] == checker] == [True]
    # It must be an identity of the project that isn't retired, and it can't be retired.
    unknown = await client.put(url, json={"identity_id": uuid.uuid4().hex}, headers=AS_ALICE)
    assert unknown.status_code == 404
    retire = {"reason": "Done"}
    busy = await client.post(_url(project_id, f"/{checker}/retire"), json=retire, headers=AS_ALICE)
    assert busy.status_code == 409
    retired = await client.post(
        _url(project_id, f"/{other}/retire"), json=retire, headers=AS_ALICE
    )
    assert retired.status_code == 200
    to_retired = await client.put(url, json={"identity_id": other}, headers=AS_ALICE)
    assert to_retired.status_code == 400
    # A Manager in person may rename it, but an agent may not. Deleting it, or
    # choosing none, clears the choice.
    renamed = await client.patch(
        _url(project_id, f"/{checker}"), json={"name": "Approver"}, headers=AS_BOB
    )
    assert renamed.status_code == 200, renamed.text
    by_agent = await client.patch(
        _url(project_id, f"/{checker}"), json={"name": "Taken"}, headers=_from_agent(db_uri, BOB)
    )
    assert by_agent.status_code == 403, by_agent.text
    assert (
        await client.delete(_url(project_id, f"/{checker}"), headers=AS_ALICE)
    ).status_code == 200
    assert (await client.get(_url(project_id), headers=AS_ALICE)).json()[
        "reviewer_identity_id"
    ] is None
    cleared = await client.put(url, json={"identity_id": None}, headers=AS_ALICE)
    assert cleared.status_code == 200 and cleared.json()["identity_id"] is None


async def test_the_service_rechecks_levels_for_callers_that_skip_the_routes(
    board: Any, db_uri: str
) -> None:
    from omnigent.factory import identities

    _client, app, project_id = board
    factory = app.state.factory
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    # The owner holds MANAGE, like a Manager; only projects.user_id tells them apart.
    agent_of_owner = FactoryCaller(ALICE, project, LEVEL_MANAGE, uuid.uuid4().hex)
    for caller, call in (
        (FactoryCaller("bob@example.com", project, LEVEL_EDIT), identities.create_identity),
        (FactoryCaller(None, project, LEVEL_MANAGE), identities.create_identity),
        (FactoryCaller(BOB, project, LEVEL_EDIT), identities.delete_identity),
        (FactoryCaller(None, project, LEVEL_MANAGE), identities.restore_identity),
        (agent_of_owner, identities.restore_identity),
        (agent_of_owner, identities.set_router),
    ):
        argument = {"name": "X"} if call is identities.create_identity else {}
        positional = () if argument else (LEAD,)
        with pytest.raises(OmnigentError) as caught:
            call(factory, caller, *positional, **argument)
        assert caught.value.code == ErrorCode.FORBIDDEN, (caller, call)


async def test_a_manager_in_person_takes_identity_lifecycle_actions(
    board: Any, db_uri: str
) -> None:
    """Managers can manage lifecycle and routing, without changing the Lead witness."""
    from omnigent.factory import identities

    _client, app, project_id = board
    factory = app.state.factory
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    _share(db_uri, project_id, LEVEL_MANAGE)
    manager = FactoryCaller(BOB, project, LEVEL_MANAGE)
    owner = FactoryCaller(ALICE, project, LEVEL_MANAGE)
    assert factory.project_level(project, BOB) == factory.project_level(project, ALICE)
    qa = identities.create_identity(factory, manager, name="QA")["id"]
    for call, kwargs in (
        (identities.retire_identity, {"reason": "Done"}),
        (identities.restore_identity, {}),
        (identities.set_router, {}),
        (identities.delete_identity, {}),
    ):
        call(factory, manager, qa, **kwargs)
    assert identities.get_identity(factory, owner, LEAD)["is_lead"]


@pytest.mark.parametrize("key", list(LAUNCH_OVERRIDES))
async def test_a_manager_is_refused_each_launch_override_the_owner_sets(
    board: Any, db_uri: str, key: str
) -> None:
    """The launch overrides are owner-only by projects.user_id, so a Manager's MANAGE
    never sets, changes or clears one, on a new identity or an existing one."""
    client, _, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    value, other = LAUNCH_OVERRIDES[key]
    overrides = {key: value}
    created = await client.post(
        _url(project_id), json={"name": "PM", "session_overrides": overrides}, headers=AS_BOB
    )
    assert created.status_code == 403, created.text
    pm = await _create(client, project_id, "PM")
    url = _url(project_id, f"/{pm}")
    edited = await client.patch(url, json={"session_overrides": overrides}, headers=AS_BOB)
    assert edited.status_code == 403, edited.text

    owned = await client.patch(url, json={"session_overrides": overrides}, headers=AS_ALICE)
    assert owned.status_code == 200, owned.text
    assert owned.json()["session_overrides"] == overrides
    for changed in ({}, {key: other}):
        refused = await client.patch(url, json={"session_overrides": changed}, headers=AS_BOB)
        assert refused.status_code == 403, (changed, refused.text)
    # The Manager's own keys still change alongside it, leaving it as the owner set it.
    kept = {**overrides, **MANAGER_OVERRIDES}
    managed = await client.patch(url, json={"session_overrides": kept}, headers=AS_BOB)
    assert managed.status_code == 200, managed.text
    assert managed.json()["session_overrides"] == kept


async def test_a_manager_still_sets_model_effort_cost_control_and_subagent_routing(
    board: Any, db_uri: str
) -> None:
    client, _, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    body = {"name": "PM", "session_overrides": MANAGER_OVERRIDES}
    created = await client.post(_url(project_id), json=body, headers=AS_BOB)
    assert created.status_code == 200, created.text
    assert created.json()["session_overrides"] == MANAGER_OVERRIDES


async def test_a_renamed_role_keeps_its_tickets_and_its_old_name_stops_resolving(
    board: Any,
) -> None:
    client, app, project_id = board
    factory = app.state.factory
    role = await _create(client, project_id, "Reviewer")
    project = factory.project(project_id)
    owner = FactoryCaller(ALICE, project, LEVEL_MANAGE)
    by_name = [{"key": "assignee", "value": "Reviewer"}]
    filed = tickets.create_ticket(factory, owner, title="Review the login", labels=by_name)
    other = tickets.create_ticket(factory, owner, title="Review the export")
    tickets.update_ticket(factory, owner, other["id"], add_labels=by_name)

    renamed = await client.patch(
        _url(project_id, f"/{role}"), json={"name": "Code reviewer"}, headers=AS_ALICE
    )
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["id"], renamed.json()["name"]) == (role, "Code reviewer")

    shown = {"key": "assignee", "value": "Code reviewer", "identity_id": role}
    for ticket_id in (filed["id"], other["id"]):
        assert shown in tickets.get_ticket(factory, owner, ticket_id)["labels"]
    listed = {ticket["id"]: ticket for ticket in tickets.list_tickets(factory, owner)["data"]}
    assert all(shown in listed[ticket_id]["labels"] for ticket_id in (filed["id"], other["id"]))
    [created] = tickets.list_events(factory, owner, filed["id"])["data"]
    assert shown in created["payload"]["labels"]
    updated = tickets.list_events(factory, owner, other["id"])["data"][-1]
    assert shown in updated["payload"]["changes"]["labels"]

    # The old name no longer names the role; the new one does, case-insensitively.
    with pytest.raises(OmnigentError) as refused:
        tickets.create_ticket(factory, owner, title="Old name", labels=by_name)
    assert refused.value.code == ErrorCode.INVALID_INPUT
    again = tickets.create_ticket(
        factory, owner, title="New name", labels=[{"key": "assignee", "value": "code REVIEWER"}]
    )
    assert shown in again["labels"]


async def test_agent_reference_patch_preserves_omitted_and_clears_explicit_null(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    client, _, project_id = board
    agent_id = _server_agent(db_uri, tmp_path)
    response = await client.post(
        _url(project_id), json={"name": "Builder", "agent_id": agent_id}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    role = response.json()
    assert role["agent_id"] == agent_id and role["session_overrides"] == {}
    url = _url(project_id, f"/{role['id']}")
    preserved = await client.patch(
        url, json={"instructions": "Build carefully."}, headers=AS_ALICE
    )
    assert preserved.status_code == 200 and preserved.json()["agent_id"] == agent_id
    _share(db_uri, project_id, LEVEL_MANAGE)
    for headers in (AS_BOB, _from_agent(db_uri, ALICE)):
        refused = await client.patch(url, json={"agent_id": None}, headers=headers)
        assert refused.status_code == 403, refused.text
    retired = await client.patch(
        url, json={"session_overrides": {"agent_id": agent_id}}, headers=AS_ALICE
    )
    assert retired.status_code == 400, retired.text
    for method, target, body in (
        ("POST", _url(project_id), {"name": "Retired reference", "agent": agent_id}),
        ("PATCH", url, {"agent": agent_id}),
    ):
        rejected = await client.request(method, target, json=body, headers=AS_ALICE)
        assert rejected.status_code == 422, rejected.text
        assert any(
            error["loc"] == ["body", "agent"] and error["type"] == "extra_forbidden"
            for error in rejected.json()["detail"]
        )
    cleared = await client.patch(url, json={"agent_id": None}, headers=AS_ALICE)
    assert cleared.status_code == 200 and cleared.json()["agent_id"] is None
    assert cleared.json()["instructions"] == "Build carefully."
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, role["id"])
    assert stored is not None and stored.agent_id is None
