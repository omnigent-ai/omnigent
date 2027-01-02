"""Guard owner-scoped placement choices, atomic repairs and repaired role starts."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest

from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.session_overlay import with_project_defaults
from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame
from omnigent.inference_config import inference_config_scope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER
from omnigent.server.launch_resolver import AUTO_HARNESS_SENTINEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests.server.routes import test_factory_identity_sessions as sessions
from tests.server.routes.test_factory_routes import ALICE, AS_ALICE, AS_BOB, BOB, _share

pytestmark = pytest.mark.asyncio
client_for = sessions.client_for


async def test_placement_keeps_explicit_mode_with_smart_routing(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Manager can keep an explicit role mode while Smart Routing defers the harness."""
    agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        sessions.AGENT_SPECS,
        agent_id,
        ("routing-agent", "harness: claude-native\n    smart_routing_harness: auto"),
    )
    client = client_for("factory")
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    host_id = uuid.uuid4().hex
    client._transport.app.state.host_store.upsert_on_connect(host_id, "Computer", ALICE)
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=ALICE,
        config={"host_id": host_id, "workspace": "/project"},
    )
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=sessions.NATIVE_AGENT_ID,
        session_overrides={"permission_mode": "plan", "cost_control": "on"},
    )
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
    changed = await client.put(
        url,
        headers=AS_BOB,
        json={"agent": {"from": "server", "agent_id": agent_id}, "expected": expected},
    )
    assert changed.status_code == 200, changed.text
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and stored.agent_id == agent_id
    assert stored.session_overrides == {"permission_mode": "plan", "cost_control": "on"}
    assert "harness" not in stored.session_overrides


@pytest.mark.parametrize("replacement_harness", ["codex-native", "claude-native"])
async def test_placement_preserves_owner_permission_mode(
    client_for: Any, db_uri: str, tmp_path: Path, replacement_harness: str
) -> None:
    """Placement changes preserve only the owner's applicable permission mode."""
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    agents = SqlAlchemyAgentStore(db_uri)
    project_agent_id, replacement_agent_id, host_id = (uuid.uuid4().hex for _ in range(3))
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    for agent_id, harness in (
        (project_agent_id, "codex-native"),
        (replacement_agent_id, replacement_harness),
    ):
        location = f"{agent_id}/bundle"
        artifacts.put(
            location,
            bundle_files(
                {"config.yaml": sessions._spec(f"agent-{agent_id}", f"harness: {harness}")}
            ),
        )
        agents.create(agent_id, f"Agent {agent_id}", location)
    app.state.host_store.upsert_on_connect(host_id, "Computer", ALICE)
    projects = SqlAlchemyProjectStore(db_uri)
    config = {
        "host_id": host_id,
        "workspace": "/project",
        "agent_id": project_agent_id,
        "harness": "codex-native",
        "permission_mode": "read-only",
    }
    projects.update(project_id, user_id=ALICE, config=config)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, agent_id=None, session_overrides={}
    )
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    choice = {"from": "server", "agent_id": replacement_agent_id}
    expected = (await client.get(url, headers=AS_ALICE)).json()["expected"]
    owner_change = await client.put(
        url, headers=AS_ALICE, json={"agent": choice, "expected": expected}
    )
    assert owner_change.status_code == 200, owner_change.text
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and "permission_mode" not in stored.session_overrides
    assert "permission_mode" not in with_project_defaults(
        stored.session_overrides, config, has_own_agent=True, agent_harness=replacement_harness
    )

    identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, agent_id=None, session_overrides={}
    )
    expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
    unchanged = await client.put(
        url, headers=AS_BOB, json={"agent": {"from": "project"}, "expected": expected}
    )
    assert unchanged.status_code == 200, unchanged.text
    before = identities.get_identity(project_id, identity_id)
    assert before is not None and before.agent_id is None and before.session_overrides == {}
    assert (
        with_project_defaults(before.session_overrides, config)["permission_mode"] == "read-only"
    )

    changed = await client.put(
        url, headers=AS_BOB, json={"agent": choice, "expected": unchanged.json()}
    )
    if replacement_harness == "claude-native":
        assert changed.status_code == 422, changed.text
        assert "the owner must choose a mode first" in changed.json()["detail"]
        assert identities.get_identity(project_id, identity_id) == before
    else:
        assert changed.status_code == 200, changed.text
        stored = identities.get_identity(project_id, identity_id)
        assert stored is not None and stored.agent_id == replacement_agent_id
        assert stored.session_overrides["permission_mode"] == "read-only"
        assert (
            with_project_defaults(
                stored.session_overrides,
                config,
                has_own_agent=True,
                agent_harness=replacement_harness,
            )["permission_mode"]
            == "read-only"
        )


@pytest.mark.parametrize(
    ("own_agent", "overrides", "project_harness", "project_mode", "expected_overrides"),
    [
        pytest.param(True, {}, "claude-native", "acceptEdits", {}, id="own-agent"),
        pytest.param(
            False,
            {"harness": "claude-native"},
            "codex-native",
            "read-only",
            {"harness": "claude-native"},
            id="harness-override",
        ),
        pytest.param(False, {}, AUTO_HARNESS_SENTINEL, "read-only", {}, id="auto-harness"),
        pytest.param(False, {}, None, "read-only", {}, id="unset-harness"),
    ],
)
async def test_placement_leaves_inapplicable_project_mode_alone(
    client_for: Any,
    db_uri: str,
    own_agent: bool,
    overrides: dict[str, Any],
    project_harness: str | None,
    project_mode: str,
    expected_overrides: dict[str, Any],
) -> None:
    """A Manager changing agents cannot introduce an inapplicable project mode."""
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    host_id = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(host_id, "Computer", ALICE)
    config = {
        "host_id": host_id,
        "workspace": "/project",
        "agent_id": sessions.PROJECT_AGENT_ID,
        "permission_mode": project_mode,
        **({"harness": project_harness} if project_harness is not None else {}),
    }
    SqlAlchemyProjectStore(db_uri).update(project_id, user_id=ALICE, config=config)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=sessions.NATIVE_AGENT_ID if own_agent else None,
        session_overrides=overrides,
    )
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
    changed = await client.put(
        url,
        headers=AS_BOB,
        json={
            "agent": {"from": "server", "agent_id": sessions.NATIVE_PARENT_AGENT_ID},
            "expected": expected,
        },
    )
    assert changed.status_code == 200, changed.text
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and stored.agent_id == sessions.NATIVE_PARENT_AGENT_ID
    assert stored.session_overrides == expected_overrides
    overlay = with_project_defaults(
        stored.session_overrides, config, has_own_agent=True, agent_harness="claude-native"
    )
    assert overlay == {
        key: value
        for key, value in {**config, **expected_overrides}.items()
        if key != "permission_mode"
    }


# Guard the owner-authority boundary and unrelated overrides across the resource grid.
async def test_choice_resource_grid_and_sparse_copy(
    client_for: Any, db_uri: str, tmp_path: Path
) -> None:
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    projects = SqlAlchemyProjectStore(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    hosts = app.state.host_store
    owner_host, manager_host, unused_owner_host = (uuid.uuid4().hex for _ in range(3))
    for host_id, owner in ((owner_host, ALICE), (manager_host, BOB), (unused_owner_host, ALICE)):
        hosts.upsert_on_connect(host_id, f"Computer {host_id}", owner)
    projects.update(
        project_id,
        user_id=ALICE,
        config={
            "host_id": owner_host,
            "workspace": "/project",
            "agent_id": sessions.PROJECT_AGENT_ID,
        },
    )
    kept = {
        "harness": "claude-native",
        "permission_mode": "default",
        "mcp_services": ["example"],
        "model": "example-model",
        "terminal_launch_args": [],
    }
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={**kept, "host_id": manager_host, "workspace": "/old"},
    )
    source = identities.create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Engineer",
        session_overrides={
            "host_id": owner_host,
            "workspace": "/source",
            "use_worktree": True,
            "base_branch": "main",
            "harness": "codex-native",
        },
        agent_id=sessions.IDENTITY_AGENT_ID,
    )
    foreign = identities.create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Foreign",
        session_overrides={"host_id": manager_host, "workspace": "/foreign"},
    )
    agents = SqlAlchemyAgentStore(db_uri)
    private_id = uuid.uuid4().hex
    location = f"{private_id}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        location,
        bundle_files({"config.yaml": sessions._spec("private-name", "harness: claude-native")}),
    )
    agents.create_user_agent(private_id, "Do not disclose", location, owner=BOB)
    identities.update_identity(project_id, foreign.id, actor_user_id=ALICE, agent_id=private_id)
    owner_agent_id = uuid.uuid4().hex
    owner_location = f"{owner_agent_id}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        owner_location,
        bundle_files(
            {"config.yaml": sessions._spec("owner-private-name", "harness: claude-native")}
        ),
    )
    agents.create_user_agent(owner_agent_id, "Owner private name", owner_location, owner=ALICE)
    identities.update_identity(project_id, source.id, actor_user_id=ALICE, agent_id=owner_agent_id)
    catalog_ids = {uuid.uuid4().hex for _ in range(101)}
    for index, agent_id in enumerate(catalog_ids):
        agents.create(agent_id, f"Catalog agent {index}", f"{sessions.NATIVE_AGENT_ID}/bundle")
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    view = (await client.get(url, headers=AS_BOB)).json()
    first_page = agents.list(limit=100)
    assert view["agent_next_after"] == first_page.last_id
    first_choices = [
        item for item in view["choices"]["agent"] if item["choice"]["from"] == "server"
    ]
    assert len(first_choices) == 100
    later = (
        await client.get(url, headers=AS_BOB, params={"agent_after": view["agent_next_after"]})
    ).json()
    assert later["agent_next_after"] is None
    later_choice = next(
        item["choice"]
        for item in later["choices"]["agent"]
        if item["choice"].get("agent_id") in catalog_ids
    )
    assert later_choice not in [item["choice"] for item in first_choices]
    assert "host" in view["unavailable"]
    assert {item["choice"].get("identity_id") for item in view["choices"]["placement"]} == {
        None,
        source.id,
    }
    assert unused_owner_host not in str(view) and "Do not disclose" not in str(view)
    assert "Owner private name" not in str(view)
    assert any(item["label"] == "The Engineer's agent" for item in view["choices"]["agent"])
    role_page = (await client.get(url, headers=AS_BOB, params={"identity_limit": 1})).json()
    assert role_page["identity_next_after"] is not None
    role_choices = list(role_page["choices"]["placement"][1:])
    while role_page["identity_next_after"]:
        role_page = (
            await client.get(
                url,
                headers=AS_BOB,
                params={
                    "identity_limit": 1,
                    "identity_after": role_page["identity_next_after"],
                },
            )
        ).json()
        assert role_page["expected"] == view["expected"]
        role_choices.extend(role_page["choices"]["placement"][1:])
    assert any(item["choice"].get("identity_id") == source.id for item in role_choices)
    empty_page = (
        await client.get(
            url,
            headers=AS_BOB,
            params={"identity_after": "9223372036854775807:" + uuid.uuid4().hex},
        )
    ).json()
    assert empty_page["expected"] == view["expected"]
    assert len(empty_page["choices"]["placement"]) == 1
    expected = view["expected"]
    invalid = [
        {"placement": {"from": "identity", "identity_id": foreign.id}},
        {"placement": {"from": "identity", "identity_id": uuid.uuid4().hex}},
        *(
            {"placement": {"from": "host", "host_id": host_id}}
            for host_id in (manager_host, unused_owner_host, uuid.uuid4().hex)
        ),
        {"placement": {"from": "project", "workspace": "/typed"}},
        {"placement": {"from": "project", "base_branch": "other"}},
        {"placement": {"from": "project", "use_worktree": False}},
        {"agent": {"from": "server", "agent_id": private_id}},
        {"agent": {"from": "server", "agent_id": owner_agent_id}},
        {"agent": {"from": "identity", "identity_id": foreign.id}},
        {"agent": {"from": "server", "agent_id": uuid.uuid4().hex}},
    ]
    for choice in invalid:
        refused = await client.put(url, headers=AS_BOB, json={**choice, "expected": expected})
        assert refused.status_code == 422 and refused.json() == {
            "detail": "Pick one of the listed choices"
        }, refused.text
    hosts.set_offline(owner_host)
    offline = (await client.get(url, headers=AS_BOB)).json()
    assert offline["choices"]["placement"][1]["online"] is False
    copied = await client.put(
        url,
        headers=AS_BOB,
        json={
            "placement": {"from": "identity", "identity_id": source.id},
            "agent": later_choice,
            "expected": expected,
        },
    )
    assert copied.status_code == 200, copied.text
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and all(
        stored.session_overrides[key] == value for key, value in kept.items() if key != "harness"
    )
    assert "harness" not in stored.session_overrides
    assert {
        key: stored.session_overrides[key]
        for key in ("host_id", "workspace", "use_worktree", "base_branch")
    } == {
        "host_id": owner_host,
        "workspace": "/source",
        "use_worktree": True,
        "base_branch": "main",
    }
    assert stored.agent_id == later_choice["agent_id"]
    acp_id = uuid.uuid4().hex
    acp_location = f"{acp_id}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        acp_location,
        bundle_files(
            {
                "config.yaml": sessions._spec(
                    "curated-agent", "harness: acp\n    permission_mode: default"
                )
            }
        ),
    )
    agents.create(acp_id, "Curated", acp_location)
    overrides_without_mode = {
        key: value for key, value in kept.items() if key != "permission_mode"
    }
    with inference_config_scope(
        {
            "providers": {
                "example": {
                    "kind": "gateway",
                    "openai": {
                        "base_url": "https://gateway.example.invalid/v1",
                        "api_key_ref": "env:EXAMPLE_TEST_KEY",
                        "models": {"default": "model-a", "fast": "model-b"},
                    },
                }
            },
            "inference": {
                "harnesses": {
                    "acp": {"provider": "example", "model_allowlist": ["model-a", "model-b"]}
                }
            },
        }
    ):
        identities.update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            session_overrides={**overrides_without_mode, "model": "model-a"},
        )
        fresh = (await client.get(url, headers=AS_BOB)).json()["expected"]
        native_override = await client.put(
            url,
            headers=AS_BOB,
            json={"agent": {"from": "server", "agent_id": acp_id}, "expected": fresh},
        )
        assert native_override.status_code == 200, native_override.text
        project = projects.get(project_id, user_id=ALICE)
        assert project is not None
        for harness, model, valid, reselected_agent, project_only_model in (
            ("claude-native", "example-model", True, None, False),
            (None, "example-model", False, None, False),
            ("acp", "example-model", False, None, False),
            ("acp", "model-a", True, None, False),
            ("claude-native", "example-model", True, str(uuid.UUID(acp_id)), False),
            (None, "example-model", False, None, True),
        ):
            overrides = {**overrides_without_mode, "model": model}
            if project_only_model:
                projects.update(
                    project_id,
                    user_id=ALICE,
                    config={
                        **{
                            key: value
                            for key, value in project.config.items()
                            if key not in {"agent_id", "harness"}
                        },
                        "model": model,
                    },
                )
                overrides.pop("model")
            if harness is None:
                overrides.pop("harness")
            else:
                overrides["harness"] = harness
            identities.update_identity(
                project_id, identity_id, actor_user_id=ALICE, session_overrides=overrides
            )
            current = (await client.get(url, headers=AS_BOB)).json()
            assert ("model" not in current["unavailable"]) == valid, current
            repaired = await client.put(
                url,
                headers=AS_BOB,
                json={
                    "placement": {"from": "project"},
                    "expected": current["expected"],
                    **(
                        {"agent": {"from": "server", "agent_id": reselected_agent}}
                        if reselected_agent
                        else {}
                    ),
                },
            )
            assert repaired.status_code == (200 if valid else 422), repaired.text
            if reselected_agent:
                stored = identities.get_identity(project_id, identity_id)
                assert stored is not None and stored.agent_id == acp_id
                assert stored.session_overrides["harness"] == harness
            if not valid:
                assert "model" in repaired.text.lower(), repaired.text
        projects.update(project_id, user_id=ALICE, config=project.config)
    identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, session_overrides=overrides_without_mode
    )
    for choice, agent_id in (
        ({"from": "identity", "identity_id": source.id}, owner_agent_id),
        ({"from": "project"}, None),
    ):
        expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
        saved = await client.put(url, headers=AS_BOB, json={"agent": choice, "expected": expected})
        assert saved.status_code == 200 and saved.json()["agent_id"] == agent_id, saved.text
    for body in (
        {"session_overrides": {"host_id": unused_owner_host}},
        {"agent_id": sessions.NATIVE_AGENT_ID},
    ):
        assert (
            await client.patch(
                f"/v1/projects/{project_id}/identities/{identity_id}", json=body, headers=AS_BOB
            )
        ).status_code == 403
    assert (
        await client.patch(
            f"/v1/projects/{project_id}",
            json={"config": {"host_id": owner_host, "workspace": "/other"}},
            headers=AS_BOB,
        )
    ).status_code == 404


# Guard saved placement eligibility without moving a running role or probing a host.
@pytest.mark.parametrize(
    "state",
    [
        "complete",
        "sandbox",
        "missing-folder",
        "relative-folder",
        "foreign-host",
        "missing-host",
        "retired",
        "running",
        "server-default-agent",
    ],
)
async def test_project_placement_grid(client_for: Any, db_uri: str, state: str) -> None:
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    host_id = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(
        host_id, "Computer", BOB if state == "foreign-host" else ALICE
    )
    config = {"host_id": host_id, "workspace": "/project", "agent_id": sessions.PROJECT_AGENT_ID}
    if state == "sandbox":
        config["host_id"] = "__sandbox__"
    if state == "missing-folder":
        config.pop("workspace")
    if state == "relative-folder":
        config["workspace"] = "relative"
    if state == "missing-host":
        config["host_id"] = uuid.uuid4().hex
    if state == "server-default-agent":
        config.pop("agent_id")
    SqlAlchemyProjectStore(db_uri).update(project_id, user_id=ALICE, config=config)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    if state == "server-default-agent":
        identities.update_identity(project_id, identity_id, actor_user_id=ALICE, agent_id=None)
    if state == "retired":
        retired = await client.post(
            f"/v1/projects/{project_id}/identities/{identity_id}/retire",
            headers=AS_ALICE,
            json={"reason": "Not needed"},
        )
        assert retired.status_code == 200, retired.text
    before = None
    if state == "running":
        conversation = SqlAlchemyConversationStore(db_uri).create_conversation(
            title="Working",
            agent_id=sessions.IDENTITY_AGENT_ID,
            project_id=project_id,
            host_id=host_id,
            workspace="/original",
        )
        identities.set_active_session(project_id, identity_id, conversation.id)
        before = SqlAlchemyConversationStore(db_uri).get_conversation(conversation.id)
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    view = (await client.get(url, headers=AS_BOB)).json()
    expected = view["expected"]
    if state == "server-default-agent":
        assert "server default" in view["agent_name"] and "agent" not in view["unavailable"]
    result = await client.put(
        url, headers=AS_BOB, json={"placement": {"from": "project"}, "expected": expected}
    )
    valid = state in ("complete", "sandbox", "running", "server-default-agent")
    assert result.status_code == (200 if valid else 422), result.text
    if valid:
        identity = identities.get_identity(project_id, identity_id)
        assert identity is not None and "workspace" not in identity.session_overrides
    elif state == "retired":
        assert result.json() == {"detail": "Restore the role first"}
    else:
        assert "Ask the owner to fix the project's host and folder" in result.text
    if before is not None:
        assert SqlAlchemyConversationStore(db_uri).get_conversation(before.id) == before
        current_identity = identities.get_identity(project_id, identity_id)
        assert current_identity is not None and current_identity.active_session_id == before.id


# Guard concurrent repairs and revoked access through real transactional writes.
async def test_repair_conflicts_and_live_access(client_for: Any, db_uri: str) -> None:
    client = client_for("factory")
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=ALICE,
        config={"host_type": "managed", "agent_id": sessions.PROJECT_AGENT_ID},
    )
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
    body = {"placement": {"from": "project"}, "expected": expected}
    results = await asyncio.gather(*(client.put(url, headers=AS_BOB, json=body) for _ in range(2)))
    assert sorted(result.status_code for result in results) == [200, 409]
    stale = await client.put(url, headers=AS_BOB, json=body)
    assert stale.status_code == 409
    assert stale.json()["current"] == next(
        result.json() for result in results if result.status_code == 200
    )
    unlisted = await client.put(
        url,
        headers=AS_BOB,
        json={**body, "agent": {"from": "server", "agent_id": uuid.uuid4().hex}},
    )
    assert unlisted.status_code == 409 and unlisted.json() == stale.json()
    _share(db_uri, project_id, LEVEL_EDIT)
    assert (await client.put(url, headers=AS_BOB, json=body)).status_code == 403


# Guard the repaired owner's host and folder at the external launch boundary.
@pytest.mark.parametrize(
    ("repair_agent", "permission_mode", "project_harness"),
    [
        (False, None, None),
        (True, None, None),
        (True, "default", None),
        (True, "read-only", None),
        (True, None, "claude-native"),
        (True, "read-only", "claude-native"),
        (True, "default", "codex-native"),
        ("project", "read-only", "codex-native"),
    ],
    ids=[
        "placement",
        "agent-and-harness",
        "compatible-mode",
        "incompatible-mode",
        "codex-over-claude-project",
        "codex-read-only-over-claude-project",
        "claude-manual-over-codex-project",
        "reset-to-codex-project-mode",
    ],
)
async def test_lead_starts_repaired_role_as_owner(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    repair_agent: bool | str,
    permission_mode: str | None,
    project_harness: str | None,
) -> None:
    reset_to_project = repair_agent == "project"
    replacement_harness = "codex-native" if project_harness == "claude-native" else "claude-native"
    original_harness = (
        "codex-native" if reset_to_project or not project_harness else replacement_harness
    )
    if project_harness:
        monkeypatch.setitem(
            sessions.AGENT_SPECS,
            sessions.IDENTITY_AGENT_ID,
            ("original-native", f"harness: {replacement_harness}"),
        )
        monkeypatch.setitem(
            sessions.AGENT_SPECS,
            sessions.NATIVE_AGENT_ID,
            ("replacement-native", f"harness: {replacement_harness}"),
        )
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await sessions._project_with_identity(
        client, db_uri, factory_on=True
    )
    _share(db_uri, project_id, LEVEL_MANAGE)
    host_id = sessions._online_host(app, monkeypatch)
    frames = []
    answer = app.state.host_registry.send_text

    def capture(connection: Any, payload: str) -> Any:
        frames.append(decode_host_frame(payload))
        return answer(connection, payload)

    monkeypatch.setattr(app.state.host_registry, "send_text", capture)
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(
        project_id,
        user_id=ALICE,
        config={
            "host_id": host_id,
            "workspace": "/project",
            "agent_id": sessions.NATIVE_AGENT_ID
            if reset_to_project
            else sessions.PROJECT_AGENT_ID,
            **({"harness": project_harness} if project_harness else {}),
        },
    )
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={
            "host_id": uuid.uuid4().hex,
            "workspace": "/unavailable",
            **({"harness": original_harness} if repair_agent else {}),
            **({"permission_mode": permission_mode} if permission_mode else {}),
        },
    )
    before = identities.get_identity(project_id, identity_id)
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    expected = (await client.get(url, headers=AS_BOB)).json()["expected"]
    repair = await client.put(
        url,
        headers=AS_BOB,
        json={
            "placement": {"from": "project"},
            "expected": expected,
            **(
                {"agent": {"from": "project"}}
                if reset_to_project
                else {"agent": {"from": "server", "agent_id": sessions.NATIVE_AGENT_ID}}
                if repair_agent
                else {}
            ),
        },
    )
    assert not frames
    if permission_mode == "read-only" and not project_harness:
        assert repair.status_code == 422, repair.text
        assert "the owner must choose a mode first" in repair.json()["detail"]
        assert identities.get_identity(project_id, identity_id) == before
        return
    assert repair.status_code == 200, repair.text
    headers = sessions._agent_in(db_uri, project_id, host_id=host_id)
    identities.set_active_session(
        project_id, "orchestrator", headers[sessions.ORCHESTRATION_SOURCE_HEADER]
    )
    result = await sessions._start(client, project_id, identity_id, headers)
    assert result.status_code == 200, result.text
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(result.json()["session_id"])
    assert stored is not None and (stored.host_id, stored.workspace) == (host_id, "/project")
    if repair_agent:
        repaired = identities.get_identity(project_id, identity_id)
        assert repaired is not None
        if reset_to_project:
            assert repaired.agent_id is None
            assert "harness" not in repaired.session_overrides
        expected_harness = (
            None if reset_to_project else replacement_harness if project_harness else None
        )
        launch_harness = "codex-native" if reset_to_project else replacement_harness
        assert repaired.session_overrides.get("harness") == expected_harness
        assert repaired.session_overrides.get("permission_mode") == permission_mode
        assert stored.agent_id == sessions.NATIVE_AGENT_ID
        assert stored.harness_override == (
            project_harness if reset_to_project else expected_harness
        )
        if launch_harness == "claude-native":
            expected_args = ["--permission-mode", "default" if permission_mode else "auto"]
        elif permission_mode == "read-only":
            expected_args = ["--sandbox", "read-only", "--ask-for-approval", "on-request"]
        else:
            expected_args = [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="auto_review"',
            ]
        assert stored.terminal_launch_args == expected_args
        assert any(
            isinstance(frame, HostLaunchRunnerFrame)
            and frame.session_id == stored.id
            and frame.harness == launch_harness
            for frame in frames
        )
    owner = SqlAlchemyPermissionStore(db_uri).get(ALICE, stored.id)
    assert owner is not None and owner.level == LEVEL_OWNER
    assert any(
        isinstance(frame, HostLaunchRunnerFrame)
        and frame.workspace == "/project"
        and frame.session_id == stored.id
        for frame in frames
    )
