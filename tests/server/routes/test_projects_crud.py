"""Tests for the projects CRUD routes (``/v1/projects``).

The projects router is only mounted when ``create_app`` receives a
``project_store``. The standard conftest ``app`` fixture does not supply one, so
these tests build their own app/client that include it.

Two auth setups are exercised:

- **Single-user** (``project_client``) — no auth provider, so the owner scope is
  the reserved ``None``. This is the OSS / local default.
- **Multi-user** (``multi_user_client`` + ``as_user``) — header auth
  (``UnifiedAuthProvider(source="header")``), so each request's owner is the
  ``X-Forwarded-Email`` identity. Used to prove projects are owner-private: one
  user can never see or mutate another's projects.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import string
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Engine

from omnigent.db.utils import _SESSION_SETUP_OPTION
from omnigent.entities.project import (
    MANDATE_PROPOSAL_MAX_BYTES,
    MANDATE_PROPOSALS_MAX_PENDING,
    PROJECT_MANDATE_MAX_BYTES,
)
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime import user_session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import _ensure_default_native_agents, create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.db_checkouts import meter_checkouts
from tests.server.helpers import build_agent_bundle

ALICE = "alice@example.com"
BOB = "bob@example.com"
PROJECT_AGENT_ID = "187b7cb7ac30abf4debfaa578d052ec6"


@pytest.fixture
def project_agents(db_uri: str, tmp_path: Path) -> SqlAlchemyAgentStore:
    store = SqlAlchemyAgentStore(db_uri)
    bundle_key = f"{PROJECT_AGENT_ID}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        bundle_key, build_agent_bundle("project-agent")
    )
    store.create(PROJECT_AGENT_ID, "project-agent", bundle_key)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    _ensure_default_native_agents(
        store, artifacts, AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "seed-cache")
    )
    return store


def _as_user(user: str) -> dict[str, str]:
    """Header identifying the requesting user under header auth."""
    return {"X-Forwarded-Email": user}


@pytest.fixture()
def project_app(
    runtime_init: None, db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore
) -> FastAPI:
    """Build a FastAPI app that includes the project store."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=project_agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        project_store=SqlAlchemyProjectStore(db_uri),
    )


@pytest_asyncio.fixture()
async def project_client(
    project_app: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the project-enabled app."""
    transport = httpx.ASGITransport(app=project_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_create_project(project_client: httpx.AsyncClient) -> None:
    """Creating a project returns the project object."""
    resp = await project_client.post("/v1/projects", json={"name": "My Project"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "My Project"
    assert body["object"] == "project"
    assert len(body["id"]) == 32
    assert body["updated_at"] is None


async def test_create_trims_and_rejects_empty(project_client: httpx.AsyncClient) -> None:
    """Names are trimmed; empty/whitespace-only names are rejected with 422."""
    resp = await project_client.post("/v1/projects", json={"name": "  Padded  "})
    assert resp.status_code == 200
    assert resp.json()["name"] == "Padded"

    resp = await project_client.post("/v1/projects", json={"name": "   "})
    assert resp.status_code == 422


async def test_create_duplicate_name_conflicts(project_client: httpx.AsyncClient) -> None:
    """Two projects with the same name for one owner returns 409."""
    await project_client.post("/v1/projects", json={"name": "dup"})
    resp = await project_client.post("/v1/projects", json={"name": "dup"})
    assert resp.status_code == 409


async def test_list_projects(project_client: httpx.AsyncClient) -> None:
    """Listing returns the created projects."""
    await project_client.post("/v1/projects", json={"name": "A"})
    await project_client.post("/v1/projects", json={"name": "B"})
    resp = await project_client.get("/v1/projects")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    assert {p["name"] for p in body["data"]} == {"A", "B"}


async def test_list_projects_pages_in_creation_order(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """A ``limit``/``after`` request pages the caller's own projects without gaps."""
    for name in ("First", "Second", "Third"):
        await multi_user_client.post("/v1/projects", json={"name": name}, headers=_as_user(ALICE))
    bob = await multi_user_client.post("/v1/projects", json={"name": "Bob"}, headers=_as_user(BOB))

    first = await multi_user_client.get(
        "/v1/projects", params={"limit": 2}, headers=_as_user(ALICE)
    )
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["data"]) == 2
    assert page["has_more"] is True and page["last_id"] == page["data"][-1]["id"]

    rest = await multi_user_client.get(
        "/v1/projects", params={"limit": 2, "after": page["last_id"]}, headers=_as_user(ALICE)
    )
    assert rest.json()["has_more"] is False
    paged = page["data"] + rest.json()["data"]
    assert sorted(p["name"] for p in paged) == ["First", "Second", "Third"]
    # Projects created in the same second fall back to id order.
    keyset = sorted(paged, key=lambda p: (p["created_at"], p["id"]))
    assert [p["id"] for p in paged] == [p["id"] for p in keyset]

    foreign = await multi_user_client.get(
        "/v1/projects", params={"after": bob.json()["id"]}, headers=_as_user(ALICE)
    )
    assert foreign.status_code == 400
    unknown = await multi_user_client.get(
        "/v1/projects", params={"after": "0" * 32}, headers=_as_user(ALICE)
    )
    assert unknown.status_code == 400
    oversized = await multi_user_client.get(
        "/v1/projects", params={"limit": 201}, headers=_as_user(ALICE)
    )
    assert oversized.status_code == 422


async def test_get_project(project_client: httpx.AsyncClient) -> None:
    """A created project can be fetched by id; unknown ids 404."""
    created = (await project_client.post("/v1/projects", json={"name": "X"})).json()
    resp = await project_client.get(f"/v1/projects/{created['id']}")
    assert resp.status_code == 200
    assert resp.json()["name"] == "X"

    missing = await project_client.get(f"/v1/projects/{'0' * 32}")
    assert missing.status_code == 404


async def test_rename_project(project_client: httpx.AsyncClient) -> None:
    """PATCH renames the project and stamps ``updated_at``."""
    created = (await project_client.post("/v1/projects", json={"name": "Old"})).json()
    resp = await project_client.patch(f"/v1/projects/{created['id']}", json={"name": "New"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "New"
    assert body["updated_at"] is not None


async def test_rename_missing_project_404(project_client: httpx.AsyncClient) -> None:
    """Renaming an unknown project returns 404."""
    resp = await project_client.patch(f"/v1/projects/{'0' * 32}", json={"name": "X"})
    assert resp.status_code == 404


async def test_create_defaults_to_empty_config(project_client: httpx.AsyncClient) -> None:
    """A project created without a config field reports an empty config."""
    body = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    assert body["config"] == {}


async def test_create_and_get_roundtrips_config(project_client: httpx.AsyncClient) -> None:
    """A config passed on create round-trips through the create + get responses."""
    cfg = {"workspace": "/work/repo", "icon": "🔧"}
    created = (
        await project_client.post("/v1/projects", json={"name": "Configured", "config": cfg})
    ).json()
    assert created["config"] == cfg
    fetched = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert fetched["config"] == cfg


async def test_create_with_a_git_default_and_no_host_online_starts_the_lead_without_a_worktree(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """With no host to make its worktree on, the Lead starts in the plain workspace."""
    cfg = {"workspace": "/work/repo", "git": {"branch_name": "feature/project"}}
    created = await project_client.post("/v1/projects", json={"name": "Git", "config": cfg})
    assert created.status_code == 200, created.text
    # The default is still saved for the sessions started later on a host.
    assert created.json()["config"] == cfg
    lead = SqlAlchemyConversationStore(db_uri).get_conversation(created.json()["main_session_id"])
    assert lead is not None and lead.project_id == created.json()["id"]
    assert lead.git_branch is None


async def test_role_sessions_and_a_new_lead_start_without_a_worktree_while_no_host_is_online(
    project_client: httpx.AsyncClient, project_app: FastAPI, db_uri: str
) -> None:
    """A git default doesn't stop a role's session or a replacement Lead from starting."""
    from omnigent.server.project_orchestrator_rollover import start_fresh_main_session

    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    cfg = {"workspace": "/work/repo", "git": {"branch_name": "feature/project"}}
    saved = await project_client.patch(f"/v1/projects/{created['id']}", json={"config": cfg})
    assert saved.status_code == 200, saved.text
    conversations = SqlAlchemyConversationStore(db_uri)

    pm = await project_client.post(
        f"/v1/projects/{created['id']}/identities", json={"name": "PM", "instructions": "Plan."}
    )
    assert pm.status_code == 200, pm.text
    role = conversations.get_conversation(pm.json()["active_session_id"])
    assert role is not None and role.git_branch is None

    conversations.update_conversation(created["main_session_id"], archived=True)
    project = SqlAlchemyProjectStore(db_uri).get(created["id"], user_id=created["owner_user_id"])
    new_lead_id = await start_fresh_main_session(
        project_app,
        project,
        user_id=created["owner_user_id"],
        expected_main_session_id=created["main_session_id"],
    )
    new_lead = conversations.get_conversation(new_lead_id)
    assert new_lead is not None and new_lead.project_id == created["id"]
    assert new_lead.git_branch is None


@pytest.mark.parametrize(
    "repository",
    [
        {"url": "https://git.example.com/team/app.git", "branch": "main"},
        # A legacy bare string, and a null, are stored as-is; the composer ignores them.
        "https://git.example.com/team/app.git",
        None,
    ],
    ids=["object", "legacy-string", "null"],
)
async def test_repository_config_is_stored_opaquely(
    project_client: httpx.AsyncClient, repository: object
) -> None:
    """The saved repository round-trips through create, get and rename untouched."""
    config = {"agent_id": "187b7cb7ac30abf4debfaa578d052ec6", "repository": repository}
    created = (
        await project_client.post("/v1/projects", json={"name": "Repo", "config": config})
    ).json()
    assert created["config"] == config
    fetched = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert fetched["config"] == config
    renamed = await project_client.patch(f"/v1/projects/{created['id']}", json={"name": "Renamed"})
    assert renamed.json()["config"] == config


async def test_patch_replaces_config(project_client: httpx.AsyncClient) -> None:
    """PATCH with a new config replaces the stored one and stamps updated_at."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "config": {"workspace": "/work/old"}}
        )
    ).json()
    resp = await project_client.patch(
        f"/v1/projects/{created['id']}", json={"config": {"host_id": "new", "model": "m"}}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["config"] == {"host_id": "new", "model": "m"}
    assert body["updated_at"] is not None


async def test_patch_without_config_preserves_it(project_client: httpx.AsyncClient) -> None:
    """A PATCH that omits config (e.g. a rename) leaves the stored config intact."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "config": {"workspace": "/work/keep"}}
        )
    ).json()
    renamed = await project_client.patch(f"/v1/projects/{created['id']}", json={"name": "P2"})
    assert renamed.json()["config"] == {"workspace": "/work/keep"}


async def test_patch_empty_config_clears_it(project_client: httpx.AsyncClient) -> None:
    """PATCH with config={} clears the stored defaults (distinct from omitting)."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "config": {"workspace": "/work/drop"}}
        )
    ).json()
    resp = await project_client.patch(f"/v1/projects/{created['id']}", json={"config": {}})
    assert resp.json()["config"] == {}


async def test_mandate_round_trips_trims_and_clears(project_client: httpx.AsyncClient) -> None:
    """A mandate is stored trimmed, survives unrelated edits and clears when blank."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "mandate": "  Only edit docs/.\n\n- No pushes.  "}
        )
    ).json()
    assert created["mandate"] == "Only edit docs/.\n\n- No pushes."
    path = f"/v1/projects/{created['id']}"
    renamed = (await project_client.patch(path, json={"name": "P2"})).json()
    assert renamed["mandate"] == created["mandate"]
    assert renamed["config"] == {}
    replaced = (await project_client.patch(path, json={"mandate": "Read-only review."})).json()
    assert replaced["mandate"] == "Read-only review."
    assert replaced["updated_at"] is not None
    assert (await project_client.get(path)).json()["mandate"] == "Read-only review."
    assert (await project_client.patch(path, json={"mandate": "  "})).json()["mandate"] is None
    plain = (await project_client.post("/v1/projects", json={"name": "Plain"})).json()
    assert plain["mandate"] is None


async def test_mandate_size_is_bounded(project_client: httpx.AsyncClient) -> None:
    """The limit counts UTF-8 bytes, so a mandate always fits its stored column."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    path = f"/v1/projects/{created['id']}"
    fits = "é" * (PROJECT_MANDATE_MAX_BYTES // 2)
    assert (await project_client.patch(path, json={"mandate": fits})).json()["mandate"] == fits
    too_large = await project_client.patch(path, json={"mandate": fits + "é"})
    assert too_large.status_code == 400
    assert "project mandate too large" in too_large.text
    assert (await project_client.get(path)).json()["mandate"] == fits
    # Within the byte limit but too random to compress into the stored column.
    noise = "".join(random.Random(3).choices(string.ascii_letters, k=PROJECT_MANDATE_MAX_BYTES))
    refused = await project_client.patch(path, json={"mandate": noise})
    assert refused.status_code == 400
    assert "too large to store" in refused.text
    assert (await project_client.get(path)).json()["mandate"] == fits


async def test_agents_cannot_set_or_change_a_mandate(project_client: httpx.AsyncClient) -> None:
    """The sessions a mandate bounds can still rename a project, but not rewrite its mandate."""
    created = (
        await project_client.post("/v1/projects", json={"name": "P", "mandate": "Stay in docs/."})
    ).json()
    agent = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    path = f"/v1/projects/{created['id']}"
    refused = await project_client.patch(path, json={"mandate": "Anything goes."}, headers=agent)
    assert refused.status_code == 403
    renamed = await project_client.patch(path, json={"name": "P2"}, headers=agent)
    assert renamed.json()["mandate"] == "Stay in docs/."
    create = await project_client.post(
        "/v1/projects", json={"name": "Q", "mandate": "Mine."}, headers=agent
    )
    assert create.status_code == 403


async def test_session_snapshot_returns_the_mandate_only_on_request(
    project_client: httpx.AsyncClient,
) -> None:
    """Runners opt in to the mandate; ordinary snapshot reads stay unchanged."""
    created = (
        await project_client.post("/v1/projects", json={"name": "P", "mandate": "Stay in docs/."})
    ).json()
    path = f"/v1/sessions/{created['main_session_id']}"
    assert (await project_client.get(path)).json()["project_mandate"] is None
    requested = await project_client.get(
        path, params={"include_items": "false", "include_project_mandate": "true"}
    )
    assert requested.json()["project_mandate"] == "Stay in docs/."
    await project_client.patch(f"/v1/projects/{created['id']}", json={"mandate": "Docs only."})
    requested = await project_client.get(path, params={"include_project_mandate": "true"})
    assert requested.json()["project_mandate"] == "Docs only."


async def test_agent_proposals_wait_for_the_owner_before_reaching_any_session(
    project_client: httpx.AsyncClient,
) -> None:
    """An agent can propose a mandate addition, but only the owner can apply it."""
    created = (
        await project_client.post("/v1/projects", json={"name": "P", "mandate": "Stay in docs/."})
    ).json()
    source = created["main_session_id"]
    agent = {ORCHESTRATION_SOURCE_HEADER: source}
    base = f"/v1/projects/{created['id']}/mandate/proposals"
    proposed = await project_client.post(
        base, json={"text": "  Attach a video to every change.  "}, headers=agent
    )
    assert proposed.status_code == 200
    proposal = proposed.json()["proposal"]
    assert proposed.json()["review_path"] == (
        f"/projects/{created['id']}?tab=rules&section=mandate&review=1"
    )
    assert proposal["text"] == "Attach a video to every change."
    assert proposal["session_id"] == source
    project = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert project["mandate"] == "Stay in docs/."
    assert [entry["id"] for entry in project["mandate_proposals"]] == [proposal["id"]]
    snapshot = await project_client.get(
        f"/v1/sessions/{source}", params={"include_project_mandate": "true"}
    )
    assert snapshot.json()["project_mandate"] == "Stay in docs/."

    accept = f"{base}/{proposal['id']}/accept"
    assert (await project_client.post(accept, headers=agent)).status_code == 403
    assert (
        await project_client.delete(f"{base}/{proposal['id']}", headers=agent)
    ).status_code == 403
    accepted = (await project_client.post(accept)).json()
    assert accepted["mandate"] == "Stay in docs/.\n\nAttach a video to every change."
    assert accepted["mandate_proposals"] == []
    assert (await project_client.post(accept)).status_code == 404

    dismissed_id = (await project_client.post(base, json={"text": "Skip tests."})).json()[
        "proposal"
    ]["id"]
    dismissed = (await project_client.delete(f"{base}/{dismissed_id}")).json()
    assert dismissed["mandate_proposals"] == []
    assert dismissed["mandate"] == accepted["mandate"]


async def test_replacement_proposals_show_their_target_apply_on_accept_and_go_stale(
    project_client: httpx.AsyncClient,
) -> None:
    """Agents propose section and whole-text replacements; only fresh ones can be accepted."""
    mandate = "# Rules\n\n## Push\n\nAsk first.\n\n## Git\n\nTrailer."
    created = (
        await project_client.post("/v1/projects", json={"name": "P", "mandate": mandate})
    ).json()
    agent = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    base = f"/v1/projects/{created['id']}/mandate/proposals"
    section = await project_client.post(
        base,
        json={
            "mode": "replace_section",
            "section": "push",
            "text": "## Push\n\nPush Verified work.",
        },
        headers=agent,
    )
    assert section.status_code == 200, section.text
    proposal = section.json()["proposal"]
    assert proposal["mode"] == "replace_section" and proposal["section"] == "push"
    assert proposal["current_text"] == "## Push\n\nAsk first." and proposal["stale"] is False
    delete = (
        await project_client.post(
            base, json={"mode": "replace_section", "section": "Git", "text": ""}, headers=agent
        )
    ).json()["proposal"]
    whole = (
        await project_client.post(
            base, json={"mode": "replace_all", "text": "# Rules\n\nAll new."}, headers=agent
        )
    ).json()["proposal"]
    for bad in (
        {"mode": "replace_section", "section": "Missing", "text": "x"},
        {"mode": "replace_section", "text": "x"},
        {"mode": "replace_all", "text": " "},
        {"mode": "append", "section": "Git", "text": "x"},
    ):
        assert (await project_client.post(base, json=bad, headers=agent)).status_code == 400, bad
    assert (
        await project_client.post(f"{base}/{proposal['id']}/accept", headers=agent)
    ).status_code == 403
    accepted = (await project_client.post(f"{base}/{proposal['id']}/accept")).json()
    assert accepted["mandate"] == "# Rules\n\n## Push\n\nPush Verified work.\n\n## Git\n\nTrailer."
    pending = {entry["id"]: entry for entry in accepted["mandate_proposals"]}
    # Editing the Push section leaves the Git deletion fresh but the whole-text one stale.
    assert pending[delete["id"]]["stale"] is False
    assert pending[whole["id"]]["stale"] is True
    stale = await project_client.post(f"{base}/{whole['id']}/accept")
    assert stale.status_code == 409
    assert "changed since this proposal" in stale.text
    final = (await project_client.post(f"{base}/{delete['id']}/accept")).json()
    assert final["mandate"] == "# Rules\n\n## Push\n\nPush Verified work."
    assert [entry["id"] for entry in final["mandate_proposals"]] == [whole["id"]]


async def test_mandate_proposals_are_bounded(project_client: httpx.AsyncClient) -> None:
    """Blank, oversized and excess proposals are refused; so is an overflowing accept."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    base = f"/v1/projects/{created['id']}/mandate/proposals"
    assert (await project_client.post(base, json={"text": "  "})).status_code == 400
    oversized = "x" * (MANDATE_PROPOSAL_MAX_BYTES + 1)
    assert (await project_client.post(base, json={"text": oversized})).status_code == 400
    ids = [
        (await project_client.post(base, json={"text": f"Rule {index}."})).json()["proposal"]["id"]
        for index in range(MANDATE_PROPOSALS_MAX_PENDING)
    ]
    assert (await project_client.post(base, json={"text": "One more."})).status_code == 409
    await project_client.delete(f"{base}/{ids[0]}")
    full = "y" * (PROJECT_MANDATE_MAX_BYTES - 5)
    await project_client.patch(f"/v1/projects/{created['id']}", json={"mandate": full})
    overflow = await project_client.post(f"{base}/{ids[1]}/accept")
    assert overflow.status_code == 400
    project = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert project["mandate"] == full
    assert len(project["mandate_proposals"]) == MANDATE_PROPOSALS_MAX_PENDING - 1
    missing = await project_client.post(
        f"/v1/projects/{uuid.uuid4().hex}/mandate/proposals", json={"text": "Rule."}
    )
    assert missing.status_code == 404


async def test_agents_create_and_edit_their_own_identities_but_not_the_owners(
    project_client: httpx.AsyncClient,
) -> None:
    """Agent-made identities apply at once and stay agent-editable; owner-made ones do not."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    source = created["main_session_id"]
    agent = {ORCHESTRATION_SOURCE_HEADER: source}
    identities = f"/v1/projects/{created['id']}/identities"
    pm = await project_client.post(
        identities, json={"name": " PM ", "instructions": "You own the roadmap."}, headers=agent
    )
    assert pm.status_code == 200
    assert (pm.json()["name"], pm.json()["created_by_session_id"]) == ("PM", source)
    for name in ("orchestrator", "Lead"):
        reserved = await project_client.post(
            identities, json={"name": name, "instructions": "x"}, headers=agent
        )
        assert reserved.status_code == 400
    duplicate = await project_client.post(
        identities, json={"name": "pm", "instructions": "x"}, headers=agent
    )
    assert duplicate.status_code == 409
    edited = await project_client.patch(
        f"{identities}/{pm.json()['id']}", json={"instructions": "You own pricing."}, headers=agent
    )
    assert edited.json()["instructions"] == "You own pricing."
    owners = (
        await project_client.post(identities, json={"name": "Ops", "instructions": "Mine."})
    ).json()
    assert owners["created_by_session_id"] is None
    refused = await project_client.patch(
        f"{identities}/{owners['id']}", json={"instructions": "Anything."}, headers=agent
    )
    assert refused.status_code == 403
    deleted = await project_client.delete(f"{identities}/{pm.json()['id']}", headers=agent)
    assert deleted.status_code == 403
    names = [entry["name"] for entry in (await project_client.get(identities)).json()["data"]]
    assert names[0] == "Lead" and sorted(names[1:]) == ["Ops", "PM"]


async def test_only_the_owner_edits_the_leads_charter_and_only_the_lead_reads_it(
    project_client: httpx.AsyncClient,
) -> None:
    """The Lead lists with its charter; agents can't write it, nobody renames or deletes it."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    agent = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    lead_path = f"/v1/projects/{created['id']}/identities/orchestrator"
    saved = await project_client.patch(lead_path, json={"instructions": "  Batch reviews.  "})
    assert (saved.json()["name"], saved.json()["instructions"]) == ("Lead", "Batch reviews.")
    refused = await project_client.patch(lead_path, json={"instructions": "x"}, headers=agent)
    assert refused.status_code == 403
    renamed = await project_client.patch(lead_path, json={"name": "Boss", "instructions": "x"})
    assert renamed.status_code == 400
    assert (await project_client.delete(lead_path)).status_code == 400
    # A client config replace keeps the server-owned charter.
    await project_client.patch(f"/v1/projects/{created['id']}", json={"config": {"model": "m"}})
    listed = (await project_client.get(f"/v1/projects/{created['id']}/identities")).json()
    assert listed["data"][0]["instructions"] == "Batch reviews."
    params = {"include_project_mandate": "true"}
    snapshot = await project_client.get(
        f"/v1/sessions/{created['main_session_id']}", params=params
    )
    assert snapshot.json()["project_lead_charter"] == "Batch reviews."
    persona = (
        await project_client.post(
            f"/v1/projects/{created['id']}/identities", json={"name": "PM", "instructions": "y"}
        )
    ).json()
    worker = await project_client.get(
        f"/v1/sessions/{persona['active_session_id']}", params=params
    )
    assert worker.json()["project_lead_charter"] is None
    cleared = await project_client.patch(lead_path, json={"instructions": " "})
    assert cleared.json()["instructions"] == ""
    # Its agent, model and effort are the project's defaults; agents can't change them.
    tuned = await project_client.patch(lead_path, json={"model": "m2", "effort": "high"})
    assert (tuned.json()["model"], tuned.json()["effort"]) == ("m2", "high")
    stored = (await project_client.get(f"/v1/projects/{created['id']}")).json()["config"]
    assert (stored["model"], stored["effort"]) == ("m2", "high")
    refused = await project_client.patch(lead_path, json={"model": "m3"}, headers=agent)
    assert refused.status_code == 403
    reset = await project_client.patch(lead_path, json={"effort": ""})
    assert (reset.json()["model"], reset.json()["effort"]) == ("m2", None)


async def test_the_owner_routes_events_to_a_persona_and_can_remove_the_lead(
    project_client: httpx.AsyncClient,
) -> None:
    """Routing defaults to the Lead, follows the owner's choice, then the first persona."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    project = f"/v1/projects/{created['id']}"
    lead = {"identity_id": "orchestrator", "name": "Lead"}
    assert created["router"] == lead
    pm = (await project_client.post(f"{project}/identities", json={"name": "PM"})).json()
    qa = (await project_client.post(f"{project}/identities", json={"name": "QA"})).json()
    agent = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    refused = await project_client.put(
        f"{project}/routing", json={"router_identity_id": qa["id"]}, headers=agent
    )
    assert refused.status_code == 403

    async def route(body: dict[str, object]) -> dict[str, object]:
        response = await project_client.put(f"{project}/routing", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    chosen = await route({"router_identity_id": qa["id"], "lead_removed": True})
    assert chosen["router"] == {"identity_id": qa["id"], "name": "QA"}
    listed = (await project_client.get(f"{project}/identities")).json()["data"]
    assert sorted((entry["name"], entry["router"]) for entry in listed) == [
        ("PM", False),
        ("QA", True),
    ]
    snapshot = await project_client.get(f"/v1/sessions/{qa['active_session_id']}")
    assert snapshot.json()["project_router"] is True
    lead_session = await project_client.get(f"/v1/sessions/{created['main_session_id']}")
    assert lead_session.json()["project_router"] is False
    # The router coordinates, so it sets `kind`; a worker or the removed Lead cannot.
    ticket = (await project_client.post(f"{project}/tickets", json={"title": "T"})).json()
    kind = {"labels": [{"key": "kind", "value": "fix"}]}
    for session_id, status in (
        (pm["active_session_id"], 403),
        (created["main_session_id"], 403),
        (qa["active_session_id"], 200),
    ):
        patched = await project_client.patch(
            f"{project}/tickets/{ticket['id']}",
            json=kind,
            headers={ORCHESTRATION_SOURCE_HEADER: session_id},
        )
        assert patched.status_code == status, (session_id, patched.text)
    # The router's own comment is for the owner and isn't routed back to it.
    for session_id in (qa["active_session_id"], pm["active_session_id"]):
        posted = await project_client.post(
            f"{project}/tickets/{ticket['id']}/comments",
            json={"text": f"note from {session_id[:8]}"},
            headers={ORCHESTRATION_SOURCE_HEADER: session_id},
        )
        assert posted.status_code == 201, posted.text
    comments = (
        await project_client.get(
            f"{project}/tickets/{ticket['id']}/events", params={"kind": "comment"}
        )
    ).json()["data"]
    assert [
        (event["session_id"], event["payload"]["audience"], event["notification_pending"])
        for event in comments[-2:]
    ] == [
        (qa["active_session_id"], "human", False),
        (pm["active_session_id"], "agents", True),
    ]
    # A client config replace keeps the server-owned routing settings.
    await project_client.patch(project, json={"config": {"model": "m"}})
    assert (await project_client.get(project)).json()["router"]["name"] == "QA"
    first = await route({"router_identity_id": None, "lead_removed": True})
    # Personas created in the same second order by id, so read the listing's first.
    assert first["router"] == {"identity_id": listed[0]["id"], "name": listed[0]["name"]}
    removing = await project_client.put(
        f"{project}/routing", json={"router_identity_id": "orchestrator", "lead_removed": True}
    )
    assert removing.status_code == 400
    restored = await route({"router_identity_id": None, "lead_removed": False})
    assert (restored["router"], restored["lead_removed"]) == (lead, False)


async def test_agents_open_an_identitys_one_session_but_cannot_edit_it(
    project_client: httpx.AsyncClient,
) -> None:
    """Delegating to an owner-made identity reuses the session it started with."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    agent = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (
        await project_client.post(identities, json={"name": "PM", "instructions": "Plan."})
    ).json()
    assert pm["active_session_state"] in ("idle", "busy")
    session = f"{identities}/{pm['id']}/session"
    first = await project_client.post(session, json={"expected_session_id": None}, headers=agent)
    assert first.status_code == 200, first.text
    assert first.json() == {"session_id": pm["active_session_id"], "created": False}
    again = (
        await project_client.post(session, json={"expected_session_id": None}, headers=agent)
    ).json()
    assert again == {"session_id": pm["active_session_id"], "created": False}
    snapshot = await project_client.get(
        f"/v1/sessions/{again['session_id']}", params={"include_project_mandate": "true"}
    )
    assert snapshot.json()["project_identity"] == {
        "id": pm["id"],
        "name": "PM",
        "instructions": "Plan.",
    }
    orchestrator = await project_client.post(
        f"{identities}/orchestrator/session", json={}, headers=agent
    )
    assert orchestrator.status_code == 400
    edit = await project_client.patch(
        f"{identities}/{pm['id']}", json={"instructions": "Anything."}, headers=agent
    )
    assert edit.status_code == 403
    assert (
        await project_client.delete(f"{identities}/{pm['id']}", headers=agent)
    ).status_code == 403


async def test_identity_sessions_come_back_after_delete_or_archive(
    project_client: httpx.AsyncClient,
) -> None:
    """A persona always has exactly one live session; listing restores a lost one."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (
        await project_client.post(identities, json={"name": "PM", "instructions": "Plan."})
    ).json()
    first = pm["active_session_id"]
    assert first is not None

    def persona(listing: dict) -> dict:
        return next(entry for entry in listing["data"] if entry["id"] == pm["id"])

    assert (await project_client.delete(f"/v1/sessions/{first}")).status_code == 200
    racing = await asyncio.gather(
        project_client.get(identities),
        project_client.get(identities),
        project_client.post(f"{identities}/{pm['id']}/session", json={}),
    )
    seen = {persona(racing[0].json())["active_session_id"]}
    seen |= {persona(racing[1].json())["active_session_id"], racing[2].json()["session_id"]}
    assert len(seen) == 1 and first not in seen
    restored = persona((await project_client.get(identities)).json())
    second = restored["active_session_id"]
    assert second not in (None, first)
    assert restored["active_session_state"] in ("idle", "busy")
    assert persona((await project_client.get(identities)).json())["active_session_id"] == second

    archived = await project_client.patch(f"/v1/sessions/{second}", json={"archived": True})
    assert archived.status_code == 200
    third = persona((await project_client.get(identities)).json())["active_session_id"]
    assert third not in (None, first, second)
    snapshot = (
        await project_client.get(
            f"/v1/sessions/{third}", params={"include_project_mandate": "true"}
        )
    ).json()
    assert snapshot["project_identity"]["instructions"] == "Plan."
    live = [
        session
        for session in (
            await project_client.get("/v1/sessions", params={"project_id": created["id"]})
        ).json()["data"]
        if session.get("title") == "PM" and not session.get("archived")
    ]
    assert [session["id"] for session in live] == [third]


async def test_a_roles_model_and_effort_switch_its_live_session_and_start_its_next(
    project_client: httpx.AsyncClient,
) -> None:
    """A role's edit reaches its running session; a replacement session starts with it."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (
        await project_client.post(identities, json={"name": "PM", "instructions": "Plan."})
    ).json()
    live = pm["active_session_id"]

    async def settings(session_id: str) -> tuple[str | None, str | None]:
        snapshot = (await project_client.get(f"/v1/sessions/{session_id}")).json()
        return snapshot.get("model_override"), snapshot.get("reasoning_effort")

    assert await settings(live) == (None, None)
    edit = await project_client.patch(
        f"{identities}/{pm['id']}", json={"model": "role-model", "effort": "xhigh"}
    )
    assert edit.status_code == 200, edit.text
    assert await settings(live) == ("role-model", "xhigh")
    # Clearing the effort returns the live session to the default too.
    await project_client.patch(f"{identities}/{pm['id']}", json={"effort": ""})
    assert await settings(live) == ("role-model", None)
    refused = await project_client.patch(f"{identities}/{pm['id']}", json={"model": "--x"})
    assert refused.status_code == 422

    await project_client.patch(f"{identities}/{pm['id']}", json={"effort": "high"})
    assert (await project_client.delete(f"/v1/sessions/{live}")).status_code == 200
    listing = (await project_client.get(identities)).json()["data"]
    replacement = next(entry for entry in listing if entry["id"] == pm["id"])
    assert replacement["active_session_id"] not in (None, live)
    assert await settings(replacement["active_session_id"]) == ("role-model", "high")


async def test_a_roles_compaction_size_saves_within_bounds_and_clears(
    project_client: httpx.AsyncClient,
) -> None:
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = await project_client.post(
        identities, json={"name": "PM", "instructions": "Plan.", "compact_tokens": 200_000}
    )
    assert pm.json()["compact_tokens"] == 200_000
    role = f"{identities}/{pm.json()['id']}"
    for outside in (19_999, 1_000_001):
        refused = await project_client.patch(role, json={"compact_tokens": outside})
        assert refused.status_code == 422, outside
    # A rename leaves it; 0 returns it to the project's default.
    renamed = await project_client.patch(role, json={"name": "Planner"})
    assert renamed.json()["compact_tokens"] == 200_000
    cleared = await project_client.patch(role, json={"compact_tokens": 0})
    assert cleared.json()["compact_tokens"] is None
    lead = await project_client.patch(
        f"{identities}/orchestrator", json={"compact_tokens": 200_000}
    )
    assert lead.status_code == 400


async def test_a_role_session_is_told_its_compaction_size_and_the_lead_never_is(
    project_client: httpx.AsyncClient,
) -> None:
    for outside in (19_999, "200k", True):
        refused = await project_client.post(
            "/v1/projects", json={"name": "Bad", "config": {"role_compact_tokens": outside}}
        )
        assert refused.status_code == 422, outside
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "config": {"role_compact_tokens": 200_000}}
        )
    ).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (
        await project_client.post(identities, json={"name": "PM", "instructions": "Plan."})
    ).json()
    qa = (
        await project_client.post(
            identities, json={"name": "QA", "instructions": "Test.", "compact_tokens": 50_000}
        )
    ).json()

    async def told(session_id: str) -> object:
        body = (
            await project_client.get(
                f"/v1/sessions/{session_id}", params={"include_project_mandate": "true"}
            )
        ).json()
        return (body["project_identity"] or {}).get("compact_tokens")

    # The project's default, then a role's own value; the Lead keeps its harness's.
    assert await told(pm["active_session_id"]) == 200_000
    assert await told(qa["active_session_id"]) == 50_000
    assert await told(created["main_session_id"]) is None
    viewer = (await project_client.get(f"/v1/sessions/{pm['active_session_id']}")).json()
    assert "compact_tokens" not in viewer["project_identity"]
    # null clears the project's default, so only the role that sets one keeps it.
    cleared = await project_client.patch(
        f"/v1/projects/{created['id']}", json={"config": {"role_compact_tokens": None}}
    )
    assert cleared.status_code == 200, cleared.text
    assert await told(pm["active_session_id"]) is None
    assert await told(qa["active_session_id"]) == 50_000


async def test_the_polled_team_listing_reads_each_role_in_a_batch(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Each role costs about one statement, as a non-admin owner, so the listing stays cheap."""
    alice = _as_user(ALICE)
    created = (
        await multi_user_client.post("/v1/projects", json={"name": "P"}, headers=alice)
    ).json()
    identities = f"/v1/projects/{created['id']}/identities"
    statements: list[str] = []

    def count_statement(conn, cursor, statement, params, context, executemany):  # type: ignore[no-untyped-def]
        if context is not None and not context.execution_options.get(_SESSION_SETUP_OPTION):
            statements.append(statement)

    async def listing_with_roles(roles: int) -> tuple[int, list[dict[str, Any]]]:
        listed = (await multi_user_client.get(identities, headers=alice)).json()["data"]
        for number in range(len(listed) - 1, roles):
            role = {"name": f"Role {number}", "instructions": "Plan."}
            await multi_user_client.post(identities, json=role, headers=alice)
        statements.clear()
        listing = await multi_user_client.get(identities, headers=alice)
        assert listing.status_code == 200, listing.text
        return len(statements), listing.json()["data"]

    event.listen(Engine, "before_cursor_execute", count_statement)
    try:
        with_two, _ = await listing_with_roles(2)
        with_six, data = await listing_with_roles(6)
    finally:
        event.remove(Engine, "before_cursor_execute", count_statement)
    assert (with_six - with_two) / 4 <= 3, (with_two, with_six)
    assert data[0]["active_session_state"] == "active"
    assert {entry["active_session_state"] for entry in data[1:]} <= {"idle", "busy"}
    assert len(data) == 7


async def test_listing_projects_reads_them_in_batches_not_once_per_project(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """More projects add no statements; owned and shared ones keep their router and Lead."""
    alice, bob = _as_user(ALICE), _as_user(BOB)
    shared = await multi_user_client.post("/v1/projects", json={"name": "Bob's"}, headers=bob)
    shared_id = shared.json()["id"]
    added = await multi_user_client.post(
        f"/v1/projects/{shared_id}/shares", json={"user_id": ALICE}, headers=bob
    )
    assert added.status_code == 200, added.text
    statements: list[str] = []

    def count_statement(conn, cursor, statement, params, context, executemany):  # type: ignore[no-untyped-def]
        if context is not None and not context.execution_options.get(_SESSION_SETUP_OPTION):
            statements.append(statement)

    async def listing_with_own(count: int) -> tuple[int, list[dict[str, Any]]]:
        listed = (await multi_user_client.get("/v1/projects", headers=alice)).json()["data"]
        for number in range(len(listed) - 1, count):
            made = await multi_user_client.post(
                "/v1/projects", json={"name": f"Own {number}"}, headers=alice
            )
            assert made.status_code == 200, made.text
        statements.clear()
        listing = await multi_user_client.get("/v1/projects", headers=alice)
        assert listing.status_code == 200, listing.text
        return len(statements), listing.json()["data"]

    event.listen(Engine, "before_cursor_execute", count_statement)
    try:
        with_two, _ = await listing_with_own(2)
        with_six, data = await listing_with_own(6)
    finally:
        event.remove(Engine, "before_cursor_execute", count_statement)
    assert with_six == with_two, (with_two, with_six)
    # Projects, order, roles, Lead sessions, and admin and grants per distinct owner.
    assert with_six <= 10, with_six
    assert len(data) == 7
    by_name = {project["name"]: project for project in data}
    assert by_name["Bob's"]["shared"] is True
    assert {project["main_session_state"] for project in data} == {"active"}
    assert {project["router"]["name"] for project in data} == {"Lead"}
    assert all(not project["shared"] for name, project in by_name.items() if name != "Bob's")


async def test_each_listed_project_matches_its_own_read_in_every_lead_state(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The batched listing decides each Lead's state and router as the one-project read does."""
    alice, bob = _as_user(ALICE), _as_user(BOB)
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)

    async def made(name: str, headers: dict[str, str]) -> dict[str, Any]:
        response = await multi_user_client.post(
            "/v1/projects", json={"name": name}, headers=headers
        )
        assert response.status_code == 200, response.text
        return response.json()

    await made("Active", alice)
    archived = await made("Archived", alice)
    await multi_user_client.patch(
        f"/v1/sessions/{archived['main_session_id']}", json={"archived": True}, headers=alice
    )
    moved = await made("Moved", alice)
    conversations.set_conversation_project(moved["main_session_id"], None)
    projects.create(uuid.uuid4().hex, "Absent", ALICE)
    missing = projects.create(uuid.uuid4().hex, "Missing", ALICE)
    projects.update(missing.id, user_id=ALICE, main_session_id=uuid.uuid4().hex)
    shared = await made("Bob's", bob)
    await multi_user_client.post(
        f"/v1/projects/{shared['id']}/shares", json={"user_id": ALICE}, headers=bob
    )
    # A Lead filed in the project that its owner holds no grant on.
    foreign = await made("Foreign Lead", alice)
    bobs_session = (await made("Bob's other", bob))["main_session_id"]
    conversations.set_conversation_project(bobs_session, foreign["id"])
    projects.update(
        foreign["id"],
        user_id=ALICE,
        main_session_id=bobs_session,
        expected_main_session_id=foreign["main_session_id"],
    )
    identities = f"/v1/projects/{shared['id']}/identities"
    await multi_user_client.post(
        identities, json={"name": "PM", "instructions": "Plan."}, headers=bob
    )

    listed = (await multi_user_client.get("/v1/projects", headers=alice)).json()["data"]
    for project in listed:
        alone = await multi_user_client.get(f"/v1/projects/{project['id']}", headers=alice)
        assert alone.json() == project, project["name"]
    assert {project["name"]: project["main_session_state"] for project in listed} == {
        "Active": "active",
        "Archived": "archived",
        "Moved": "unavailable",
        "Absent": "absent",
        "Missing": "missing",
        "Bob's": "active",
        "Foreign Lead": "unavailable",
    }


async def test_a_role_session_read_takes_its_role_from_one_team_read(
    project_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role's session snapshot reads the team once and picks its own role from it."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (
        await project_client.post(identities, json={"name": "PM", "instructions": "Plan."})
    ).json()
    await project_client.post(identities, json={"name": "QA", "instructions": "Test."})
    team_reads: list[str] = []
    get_team = SqlAlchemyProjectStore.get_team

    def counted_team_read(self, project_id, *, user_id):  # type: ignore[no-untyped-def]
        team_reads.append(project_id)
        return get_team(self, project_id, user_id=user_id)

    def separate_role_read(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the session read looked its role up separately")

    monkeypatch.setattr(SqlAlchemyProjectStore, "get_team", counted_team_read)
    monkeypatch.setattr(SqlAlchemyProjectStore, "get_identity", separate_role_read)

    # What a runner and the chat poll: no items, liveness or usage.
    polled = {"include_items": "false", "include_liveness": "false", "include_usage": "false"}
    with meter_checkouts() as role_meter:
        role = await project_client.get(
            f"/v1/sessions/{pm['active_session_id']}",
            params={**polled, "include_project_mandate": "true"},
        )
    assert role.status_code == 200, role.text
    body = role.json()
    assert body["project_identity"] == {"id": pm["id"], "name": "PM", "instructions": "Plan."}
    assert (body["project_main_session"], body["project_router"]) == (False, False)
    assert team_reads == [created["id"]]

    team_reads.clear()
    with meter_checkouts() as lead_meter:
        lead = (
            await project_client.get(f"/v1/sessions/{created['main_session_id']}", params=polled)
        ).json()
    assert (lead["project_main_session"], lead["project_router"]) == (True, True)
    assert lead["project_identity"] is None
    assert team_reads == [created["id"]]
    # Access, the session, its agent and the kept team share one connection. Adding the
    # roles cleared the kept team, so the role's read rebuilt it on a fresh one.
    assert role_meter.names[1:] == ["omnigent.project_store.select_project_team"]
    assert (role_meter.checkouts, lead_meter.checkouts) == (2, 1), (
        role_meter.names,
        lead_meter.names,
    )


async def test_a_deleted_orchestrator_comes_back_but_an_archived_one_waits(
    project_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing identities restores a deleted main session; archive and rollover are left alone."""
    from omnigent.server import project_orchestrator_rollover as rollover

    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    first = created["main_session_id"]

    async def orchestrator() -> dict:
        return (await project_client.get(identities)).json()["data"][0]

    assert (await project_client.delete(f"/v1/sessions/{first}")).status_code == 200
    monkeypatch.setitem(rollover._project_rollovers, created["id"], first)
    waiting = await orchestrator()
    assert (waiting["active_session_id"], waiting["active_session_state"]) == (first, "missing")
    monkeypatch.delitem(rollover._project_rollovers, created["id"])

    racing = await asyncio.gather(orchestrator(), orchestrator())
    second = racing[0]["active_session_id"]
    assert second not in (None, first)
    assert {entry["active_session_id"] for entry in racing} == {second}
    assert racing[0]["active_session_state"] == "active"
    project = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert project["main_session_id"] == second

    await project_client.patch(f"/v1/sessions/{second}", json={"archived": True})
    archived = await orchestrator()
    assert (archived["active_session_id"], archived["active_session_state"]) == (
        second,
        "archived",
    )


async def test_a_rollover_is_refused_while_the_lead_compacts(
    project_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Roll over button says why it can't run mid-compaction instead of racing it."""
    from omnigent.server import project_orchestrator_rollover as rollover

    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    lead = created["main_session_id"]

    async def owner_may_roll_over(request, user_id, conv, permission_store):
        del request, user_id, conv, permission_store

    # Who may roll over is tested elsewhere; this fixture has no signed-in owner.
    monkeypatch.setattr(rollover, "authorize_rollover", owner_may_roll_over)
    compacting = asyncio.create_task(asyncio.sleep(3600))
    monkeypatch.setitem(rollover._pending_compactions, lead, compacting)
    try:
        refused = await project_client.post(
            f"/v1/sessions/{lead}/events", json={"type": "rollover_orchestrator", "data": {}}
        )
    finally:
        compacting.cancel()

    assert refused.status_code == 409, refused.text
    assert "compacting its history right now" in refused.text
    assert not rollover.rollover_pending(lead)


async def test_a_comment_ccing_a_persona_reaches_only_that_personas_session(
    project_client: httpx.AsyncClient, project_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@PM in a comment is recorded and delivered to PM's session; Designer isn't woken."""
    from omnigent.server.persona_mentions import mention_stable_id
    from omnigent.server.routes import project_tickets

    delivered: list[tuple[str, str, str]] = []

    async def deliver_to_session(app, project, session_id, *, stable_id, text, **_) -> bool:
        delivered.append((session_id, stable_id, text))
        return True

    monkeypatch.setattr(
        project_app.state.project_ticket_notifications,
        "deliver_to_session",
        deliver_to_session,
        raising=False,
    )
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    pm = (await project_client.post(identities, json={"name": "PM", "instructions": "x"})).json()
    await project_client.post(identities, json={"name": "Designer", "instructions": "y"})
    tickets = f"/v1/projects/{created['id']}/tickets"
    ticket = (await project_client.post(tickets, json={"title": "Stuck"})).json()
    posted = await project_client.post(
        f"{tickets}/{ticket['id']}/comments", json={"text": "cc @pm can you scope this?"}
    )
    assert posted.status_code == 201
    await asyncio.gather(*project_tickets._mention_tasks)
    assert [(session, stable) for session, stable, _ in delivered] == [
        (pm["active_session_id"], mention_stable_id(f"{ticket['id']}:1", pm["id"]))
    ]
    assert 'ticket "Stuck"' in delivered[0][2] and "cc @pm can you scope this?" in delivered[0][2]
    events = (
        await project_client.get(f"{tickets}/{ticket['id']}/events", params={"kind": "comment"})
    ).json()["data"]
    assert events[-1]["payload"]["mentions"] == [{"id": pm["id"], "name": "PM"}]
    # A mention quoted in code describes PM and wakes nobody.
    quoted = await project_client.post(
        f"{tickets}/{ticket['id']}/comments",
        json={"text": "The test posts `@pm land this` and:\n```\n@PM again\n```"},
    )
    assert quoted.status_code == 201
    await asyncio.gather(*project_tickets._mention_tasks)
    assert len(delivered) == 1
    events = (
        await project_client.get(f"{tickets}/{ticket['id']}/events", params={"kind": "comment"})
    ).json()["data"]
    assert "mentions" not in events[-1]["payload"]


async def test_review_routes_worker_and_reviewer_and_binds_approval_to_a_commit(
    project_client: httpx.AsyncClient, project_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entering Review hands off to the Reviewer; comments route both ways; approval is gated."""
    from omnigent.server.routes import project_tickets

    delivered: list[tuple[str, str]] = []

    async def deliver_to_session(app, project, session_id, *, stable_id, text, **_) -> bool:
        delivered.append((session_id, text))
        return True

    monkeypatch.setattr(
        project_app.state.project_ticket_notifications,
        "deliver_to_session",
        deliver_to_session,
        raising=False,
    )

    async def settle() -> list[tuple[str, str]]:
        await asyncio.gather(*project_tickets._mention_tasks)
        drained = list(delivered)
        delivered.clear()
        return drained

    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    reviewer = (
        await project_client.post(identities, json={"name": "Reviewer", "instructions": "r"})
    ).json()["active_session_id"]
    worker = (
        await project_client.post(identities, json={"name": "Builder", "instructions": "b"})
    ).json()["active_session_id"]
    as_reviewer = {ORCHESTRATION_SOURCE_HEADER: reviewer}
    as_worker = {ORCHESTRATION_SOURCE_HEADER: worker}
    tickets = f"/v1/projects/{created['id']}/tickets"
    stages = (await project_client.get(f"{tickets}/stages")).json()["stages"]
    review_stage = {"id": "code_review", "name": "Code review"}
    staged = await project_client.put(
        f"{tickets}/stages", json={"stages": [*stages[:2], review_stage, *stages[2:]]}
    )
    assert staged.status_code == 200, staged.text
    ticket = (
        await project_client.post(tickets, json={"title": "Fix it", "description": "Done when X"})
    ).json()
    path = f"{tickets}/{ticket['id']}"
    await project_client.post(f"{path}/sessions", json={"session_id": worker}, headers=as_worker)
    first, second, third = "a" * 40, "b" * 40, "c" * 40

    moved = await project_client.patch(
        path,
        json={"stage_id": "code_review", "comment": f"Branch ptb/x at {first}, base main"},
        headers=as_worker,
    )
    assert moved.status_code == 200, moved.text
    [(session, handoff)] = await settle()
    assert session == reviewer and first in handoff and "Done when X" in handoff
    assert "Confirm the ticket's `kind` label (now unset" in handoff

    labels = [{"key": "approved", "value": first}]
    refused = await project_client.patch(path, json={"labels": labels}, headers=as_worker)
    assert refused.status_code == 403
    for key in ("owner-ok", "risk-ok"):
        sign_off = [{"key": key, "value": first}]
        for headers in (as_worker, as_reviewer):
            denied = await project_client.patch(path, json={"labels": sign_off}, headers=headers)
            assert denied.status_code == 403, denied.text
        preset = await project_client.post(
            tickets, json={"title": "Preset", "labels": sign_off}, headers=as_worker
        )
        assert preset.status_code == 403, preset.text
    kind = [{"key": "kind", "value": "fix"}]
    assert (
        await project_client.patch(path, json={"labels": kind}, headers=as_worker)
    ).status_code == 403
    for headers in (as_worker, as_reviewer):
        product = [*kind, {"key": "product-ok", "value": "yes"}]
        denied = await project_client.patch(path, json={"labels": product}, headers=headers)
        assert denied.status_code == 403, denied.text
    kinded = await project_client.patch(path, json={"labels": kind}, headers=as_reviewer)
    assert kinded.status_code == 200, kinded.text
    malformed = [{"key": "approved", "value": "abc"}]
    bad = await project_client.patch(path, json={"labels": malformed}, headers=as_reviewer)
    assert bad.status_code == 400

    finding = "Changes needed. blocking: off-by-one at x.py:3"
    await project_client.post(f"{path}/comments", json={"text": finding}, headers=as_reviewer)
    [(session, to_worker)] = await settle()
    assert session == worker and "off-by-one" in to_worker

    await project_client.post(
        f"{path}/comments", json={"text": f"Fixed in {second}"}, headers=as_worker
    )
    [(session, to_reviewer)] = await settle()
    assert session == reviewer and second in to_reviewer

    approve = [{"key": "approved", "value": second}, {"key": "risk", "value": "migration"}]
    approved = await project_client.patch(path, json={"labels": approve}, headers=as_reviewer)
    assert approved.status_code == 200
    await settle()

    # A commit in a second repository gets its own approval, which only the Reviewer sets.
    docs = "e" * 40
    both = [*approve, {"key": "approved-docs", "value": docs}]
    worker_docs = await project_client.patch(path, json={"labels": both}, headers=as_worker)
    assert worker_docs.status_code == 403
    malformed_docs = [*approve, {"key": "approved-docs", "value": "abc"}]
    bad_docs = await project_client.patch(
        path, json={"labels": malformed_docs}, headers=as_reviewer
    )
    assert bad_docs.status_code == 400
    two_repos = await project_client.patch(path, json={"labels": both}, headers=as_reviewer)
    assert two_repos.status_code == 200, two_repos.text
    await settle()
    # Reporting the other repository's approved commit, as when landing it, keeps `approved`.
    await project_client.post(
        f"{path}/comments", json={"text": f"Landed docs {docs} on main"}, headers=as_worker
    )
    await settle()
    kept_both = (await project_client.get(path)).json()
    assert {"key": "approved", "value": second} in kept_both["labels"]

    await project_client.post(
        f"{path}/comments", json={"text": f"One more commit {third}"}, headers=as_worker
    )
    await settle()
    after = (await project_client.get(path)).json()
    # A new commit clears `approved`; the other repository's approval stays for the Reviewer.
    assert {label["key"]: label.get("value") for label in after["labels"]} == {
        "risk": "migration",
        "approved-docs": docs,
    }
    notes = (await project_client.get(f"{path}/events", params={"kind": "comment"})).json()
    assert any("Approval cleared" in event["payload"]["text"] for event in notes["data"])

    # Once landed, a comment leading with another SHA (an upstream tip) keeps the record.
    reapprove = [{"key": "approved", "value": third}, {"key": "risk", "value": "migration"}]
    assert (
        await project_client.patch(path, json={"labels": reapprove}, headers=as_reviewer)
    ).status_code == 200
    landed_stage = stages[2]["id"]  # the stage right after Review
    moved = await project_client.patch(path, json={"stage_id": landed_stage}, headers=as_worker)
    assert moved.status_code == 200, moved.text
    upstream = "d" * 40
    await project_client.post(
        f"{path}/comments", json={"text": f"{upstream} is the new upstream tip"}, headers=as_worker
    )
    await settle()
    kept = (await project_client.get(path)).json()
    assert {"key": "approved", "value": third} in kept["labels"]


def _capture_deliveries(project_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Record server-delivered turns; ``await settle()`` returns and clears them."""
    from omnigent.server.routes import project_tickets

    delivered: list[tuple[str, str]] = []

    async def deliver_to_session(app, project, session_id, *, stable_id, text, **_) -> bool:
        delivered.append((session_id, text))
        return True

    monkeypatch.setattr(
        project_app.state.project_ticket_notifications,
        "deliver_to_session",
        deliver_to_session,
        raising=False,
    )

    async def settle() -> list[tuple[str, str]]:
        await asyncio.gather(*project_tickets._mention_tasks)
        drained = list(delivered)
        delivered.clear()
        return drained

    return settle


@pytest.mark.parametrize(
    ("review_stage", "pick"),
    [({"id": "review", "name": "Agent review"}, None), ({"id": "qa", "name": "QA"}, "qa")],
)
async def test_review_routing_follows_the_projects_own_review_stage(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    review_stage: dict[str, str],
    pick: str | None,
) -> None:
    """A review stage with any ID hands tickets to the Reviewer, and comments relay both ways."""
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    reviewer = (
        await project_client.post(identities, json={"name": "Reviewer", "instructions": "r"})
    ).json()["active_session_id"]
    worker = (
        await project_client.post(identities, json={"name": "Builder", "instructions": "b"})
    ).json()["active_session_id"]
    tickets = f"/v1/projects/{created['id']}/tickets"
    board = [
        {"id": "open", "name": "Open"},
        {"id": "in_progress", "name": "Working"},
        review_stage,
        {"id": "done", "name": "Done"},
    ]
    staged = await project_client.put(
        f"{tickets}/stages",
        json={"stages": board, **({"pinned_review_stage_id": pick} if pick else {})},
    )
    assert staged.status_code == 200, staged.text
    assert staged.json()["review_stage_id"] == review_stage["id"]
    assert staged.json()["pinned_review_stage_id"] == pick
    ticket = (await project_client.post(tickets, json={"title": "Fix it"})).json()
    path = f"{tickets}/{ticket['id']}"
    as_worker = {ORCHESTRATION_SOURCE_HEADER: worker}
    await project_client.post(f"{path}/sessions", json={"session_id": worker}, headers=as_worker)
    head = "a" * 40

    moved = await project_client.patch(
        path,
        json={"stage_id": review_stage["id"], "comment": f"Branch ptb/x at {head}"},
        headers=as_worker,
    )
    assert moved.status_code == 200, moved.text
    [(session, handoff)] = await settle()
    assert session == reviewer and head in handoff and "Review requested" in handoff
    await project_client.post(
        f"{path}/comments",
        json={"text": "blocking: off-by-one"},
        headers={ORCHESTRATION_SOURCE_HEADER: reviewer},
    )
    [(session, to_worker)] = await settle()
    assert session == worker and "off-by-one" in to_worker
    await project_client.post(f"{path}/comments", json={"text": "Fixed"}, headers=as_worker)
    [(session, to_reviewer)] = await settle()
    assert session == reviewer and "Fixed" in to_reviewer


async def test_the_reviewers_comment_reaches_the_assignee_when_no_worker_is_linked(
    project_client: httpx.AsyncClient, project_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role that filed its own ticket gets the verdict; a linked worker still comes first."""
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    sessions = {}
    for name in ("Reviewer", "Builder", "Helper"):
        role = await project_client.post(identities, json={"name": name, "instructions": "x"})
        sessions[name] = role.json()["active_session_id"]
    tickets = f"/v1/projects/{created['id']}/tickets"
    stages = (await project_client.get(f"{tickets}/stages")).json()["stages"]
    review_stage = {"id": "code_review", "name": "Code review"}
    staged = await project_client.put(
        f"{tickets}/stages", json={"stages": [*stages[:2], review_stage, *stages[2:]]}
    )
    assert staged.status_code == 200, staged.text
    as_builder = {ORCHESTRATION_SOURCE_HEADER: sessions["Builder"]}
    as_reviewer = {ORCHESTRATION_SOURCE_HEADER: sessions["Reviewer"]}
    filed = await project_client.post(
        tickets,
        json={"title": "Fix it", "labels": [{"key": "assignee", "value": "builder"}]},
        headers=as_builder,
    )
    assert filed.status_code == 201, filed.text
    path = f"{tickets}/{filed.json()['id']}"
    assert (await project_client.get(f"{path}/sessions")).json()["data"] == []
    moved = await project_client.patch(
        path, json={"stage_id": "code_review", "comment": f"At {'a' * 40}"}, headers=as_builder
    )
    assert moved.status_code == 200, moved.text
    [(session, _)] = await settle()
    assert session == sessions["Reviewer"]

    await project_client.post(
        f"{path}/comments", json={"text": "blocking: off-by-one"}, headers=as_reviewer
    )
    [(session, to_worker)] = await settle()
    assert session == sessions["Builder"] and "off-by-one" in to_worker

    # Once a worker is linked, it gets the Reviewer's comments and the assignee doesn't.
    linked = await project_client.post(
        f"{path}/sessions",
        json={"session_id": sessions["Helper"]},
        headers={ORCHESTRATION_SOURCE_HEADER: sessions["Helper"]},
    )
    assert linked.status_code in (200, 201), linked.text
    await project_client.post(f"{path}/comments", json={"text": "Approved"}, headers=as_reviewer)
    [(session, to_worker)] = await settle()
    assert session == sessions["Helper"] and "Approved" in to_worker


async def _deliver_person_comments(
    project_app: FastAPI, project_id: str, settle: Any
) -> list[tuple[str, str]]:
    """Run one pass of the notification worker, which hands people's comments to agents."""
    notifications = project_app.state.project_ticket_notifications
    await notifications._deliver_project(project_app, project_id, digest_due=False)
    return await settle()


@pytest.mark.parametrize(
    ("copied", "copy_label"),
    [
        ("lead", "omnigent.fork.source_id"),
        ("role", "omnigent.fork.source_id"),
        ("role", "omnigent.side_chat.source_id"),
    ],
)
async def test_a_persons_copy_of_the_lead_or_a_role_never_takes_comments_meant_for_it(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    copied: str,
    copy_label: str,
) -> None:
    """A fork or side chat someone made acts like the Lead or role, but isn't the real one.

    After the copy comments on a ticket, a person's reply reaches the real session.
    """
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    builder = (
        await project_client.post(
            f"/v1/projects/{created['id']}/identities",
            json={"name": "Builder", "instructions": "b"},
        )
    ).json()["active_session_id"]
    source = created["main_session_id"] if copied == "lead" else builder
    conversations = SqlAlchemyConversationStore(db_uri)
    copy = conversations.create_conversation(title="Fork of a role")
    conversations.set_conversation_project(copy.id, created["id"])
    conversations.set_labels(copy.id, {copy_label: source})
    tickets = f"/v1/projects/{created['id']}/tickets"
    ticket = (await project_client.post(tickets, json={"title": "Fix it"})).json()
    path = f"{tickets}/{ticket['id']}"
    posted = await project_client.post(
        f"{path}/comments",
        json={"text": "Here's the plan."},
        headers={ORCHESTRATION_SOURCE_HEADER: copy.id},
    )
    assert posted.status_code == 201, posted.text
    await settle()

    await project_client.post(f"{path}/comments", json={"text": "Why my fork?"})
    delivered = await _deliver_person_comments(project_app, created["id"], settle)

    assert copy.id not in {session for session, _ in delivered}
    if copied == "role":
        [(session, text)] = delivered
        assert session == builder and "Why my fork?" in text


async def test_a_comment_passes_over_a_session_that_is_no_role_and_not_linked(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that only commented isn't one of the ticket's agents; the assignee answers."""
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    builder = (
        await project_client.post(
            f"/v1/projects/{created['id']}/identities",
            json={"name": "Builder", "instructions": "b"},
        )
    ).json()["active_session_id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    passerby = conversations.create_conversation(title="Someone's chat")
    conversations.set_conversation_project(passerby.id, created["id"])
    tickets = f"/v1/projects/{created['id']}/tickets"
    ticket = (
        await project_client.post(
            tickets,
            json={"title": "Fix it", "labels": [{"key": "assignee", "value": "Builder"}]},
        )
    ).json()
    path = f"{tickets}/{ticket['id']}"
    posted = await project_client.post(
        f"{path}/comments",
        json={"text": "A thought."},
        headers={ORCHESTRATION_SOURCE_HEADER: passerby.id},
    )
    assert posted.status_code == 201, posted.text
    await settle()

    await project_client.post(f"{path}/comments", json={"text": "Builder, please look."})

    delivered = await _deliver_person_comments(project_app, created["id"], settle)
    assert [session for session, _ in delivered] == [builder]


async def test_a_copy_that_asked_the_open_question_still_gets_the_answer(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    copy = conversations.create_conversation(title="Fork of Lead")
    conversations.set_conversation_project(copy.id, created["id"])
    conversations.set_labels(copy.id, {"omnigent.fork.source_id": created["main_session_id"]})
    tickets = f"/v1/projects/{created['id']}/tickets"
    ticket = (await project_client.post(tickets, json={"title": "Fix it"})).json()
    path = f"{tickets}/{ticket['id']}"
    asked = await project_client.patch(
        path,
        json={
            "labels": [{"key": "needs-human", "value": "Which option?"}],
            "comment": "Which option should I take?",
        },
        headers={ORCHESTRATION_SOURCE_HEADER: copy.id},
    )
    assert asked.status_code == 200, asked.text
    await settle()

    await project_client.post(f"{path}/comments", json={"text": "Option B."})

    delivered = await _deliver_person_comments(project_app, created["id"], settle)
    # The Lead may also hear of the ask; the answer itself goes back to the copy that asked.
    assert [session for session, text in delivered if "Option B." in text] == [copy.id]


async def test_a_board_without_a_review_stage_says_so_until_one_is_picked(
    project_client: httpx.AsyncClient, project_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No stage reads as review: nothing is handed off, and the pick saves, keeps and clears."""
    settle = _capture_deliveries(project_app, monkeypatch)
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    await project_client.post(identities, json={"name": "Reviewer", "instructions": "r"})
    worker = (
        await project_client.post(identities, json={"name": "Builder", "instructions": "b"})
    ).json()["active_session_id"]
    tickets = f"/v1/projects/{created['id']}/tickets"
    board = [
        {"id": "open", "name": "Open"},
        {"id": "qa", "name": "QA"},
        {"id": "done", "name": "Done"},
    ]
    stages = f"{tickets}/stages"
    assert (await project_client.put(stages, json={"stages": board})).status_code == 200
    assert (await project_client.get(stages)).json()["review_stage_id"] is None
    ticket = (await project_client.post(tickets, json={"title": "Fix it"})).json()
    as_worker = {ORCHESTRATION_SOURCE_HEADER: worker}
    moved = await project_client.patch(
        f"{tickets}/{ticket['id']}", json={"stage_id": "qa"}, headers=as_worker
    )
    assert moved.status_code == 200, moved.text
    assert await settle() == []

    async def review_stage(**pick: Any) -> tuple[Any, Any]:
        saved = await project_client.put(stages, json={"stages": board, **pick})
        assert saved.status_code == 200, saved.text
        read = (await project_client.get(stages)).json()
        return read["review_stage_id"], read["pinned_review_stage_id"]

    assert await review_stage(pinned_review_stage_id="qa") == ("qa", "qa")
    assert await review_stage() == ("qa", "qa")  # omitted keeps the pin
    # Sending back what was read changes nothing; the derived ID is ignored.
    read = (await project_client.get(stages)).json()
    assert await review_stage(**{**read, "review_stage_id": "open", "stages": board}) == (
        "qa",
        "qa",
    )
    assert await review_stage(pinned_review_stage_id=None) == (None, None)
    for outside in ("open", "done", "gone"):
        refused = await project_client.put(
            stages, json={"stages": board, "pinned_review_stage_id": outside}
        )
        assert refused.status_code in (400, 422), refused.text
    # Removing the pinned stage drops the pin with it.
    assert await review_stage(pinned_review_stage_id="qa") == ("qa", "qa")
    smaller = [board[0], {"id": "doing", "name": "Doing"}, board[2]]
    removed = await project_client.put(stages, json={"stages": smaller, "moves": {"qa": "doing"}})
    assert removed.status_code == 200, removed.text
    assert removed.json()["review_stage_id"] is None
    project = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert "review" not in (project.get("config") or {})


async def test_delete_project(project_client: httpx.AsyncClient) -> None:
    """DELETE removes the project; a second delete 404s."""
    created = (await project_client.post("/v1/projects", json={"name": "Doomed"})).json()
    resp = await project_client.delete(f"/v1/projects/{created['id']}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    second_delete = await project_client.delete(f"/v1/projects/{created['id']}")
    assert second_delete.status_code == 404


# Every sidebar row reports the mandate proposals waiting on the caller; these
# projects have none.
_NO_MANDATE_PROPOSALS = {"mandate_proposals_waiting": 0, "mandate_proposals_since": None}


async def test_session_projects_unions_first_class_and_labels(
    project_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """GET /v1/sessions/projects dual-reads: first-class projects (with id,
    even when empty) unioned with label-only projects (id=None), by name."""
    conv_store = SqlAlchemyConversationStore(db_uri)

    # An empty first-class project — invisible to the label path, must appear.
    empty = (await project_client.post("/v1/projects", json={"name": "Empty FC"})).json()
    # A name that exists BOTH as first-class and as a label — one entry, fc id.
    both = (await project_client.post("/v1/projects", json={"name": "Both"})).json()
    conv_both = conv_store.create_conversation()
    conv_store.set_labels(conv_both.id, {"omni_project": "Both"})
    # A label-only project — no first-class row, id=None.
    conv_label = conv_store.create_conversation()
    conv_store.set_labels(conv_label.id, {"omni_project": "Label Only"})

    resp = await project_client.get("/v1/sessions/projects")
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": both["id"],
            "name": "Both",
            "icon": None,
            "owner_user_id": both["owner_user_id"],
            "home_page": None,
            **_NO_MANDATE_PROPOSALS,
        },
        {
            "id": empty["id"],
            "name": "Empty FC",
            "icon": None,
            "owner_user_id": empty["owner_user_id"],
            "home_page": None,
            **_NO_MANDATE_PROPOSALS,
        },
        {
            "id": None,
            "name": "Label Only",
            "icon": None,
            "owner_user_id": None,
            "home_page": None,
            **_NO_MANDATE_PROPOSALS,
        },
    ]


async def test_session_projects_surfaces_config_icon(
    project_client: httpx.AsyncClient,
) -> None:
    """A first-class project's ``config.icon`` surfaces in the sidebar listing
    so the folder can render the emoji; a non-string/absent icon stays None."""
    fire = (
        await project_client.post("/v1/projects", json={"name": "Fire", "config": {"icon": "🔥"}})
    ).json()
    # A config without an icon key surfaces None (default folder glyph).
    plain = (
        await project_client.post(
            "/v1/projects", json={"name": "Plain", "config": {"workspace": "/work/plain"}}
        )
    ).json()

    resp = await project_client.get("/v1/sessions/projects")
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": fire["id"],
            "name": "Fire",
            "icon": "🔥",
            "owner_user_id": fire["owner_user_id"],
            "home_page": None,
            **_NO_MANDATE_PROPOSALS,
        },
        {
            "id": plain["id"],
            "name": "Plain",
            "icon": None,
            "owner_user_id": plain["owner_user_id"],
            "home_page": None,
            **_NO_MANDATE_PROPOSALS,
        },
    ]


# ── Multi-user: projects are owner-private ─────────────────────────────


@pytest.fixture()
def multi_user_app(
    runtime_init: None, db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore
) -> FastAPI:
    """A project-enabled app with header auth, so each request has an owner."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=project_agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )


@pytest_asyncio.fixture()
async def multi_user_client(
    multi_user_app: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the multi-user (header-auth) app."""
    transport = httpx.ASGITransport(app=multi_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_list_scoped_to_requesting_owner(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Each user sees only their own projects."""
    await multi_user_client.post("/v1/projects", json={"name": "Alice A"}, headers=_as_user(ALICE))
    await multi_user_client.post("/v1/projects", json={"name": "Bob B"}, headers=_as_user(BOB))

    alice = (await multi_user_client.get("/v1/projects", headers=_as_user(ALICE))).json()
    bob = (await multi_user_client.get("/v1/projects", headers=_as_user(BOB))).json()
    assert {p["name"] for p in alice["data"]} == {"Alice A"}
    assert {p["name"] for p in bob["data"]} == {"Bob B"}


async def test_same_name_allowed_across_users(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Two users may each own a project with the same name (per-owner uniqueness)."""
    a = await multi_user_client.post(
        "/v1/projects", json={"name": "Shared"}, headers=_as_user(ALICE)
    )
    b = await multi_user_client.post(
        "/v1/projects", json={"name": "Shared"}, headers=_as_user(BOB)
    )
    assert a.status_code == 200
    assert b.status_code == 200


async def test_cannot_get_another_users_project(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Bob's project is 404 (not found), never readable, for Alice."""
    created = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "Bob only"}, headers=_as_user(BOB)
        )
    ).json()
    resp = await multi_user_client.get(f"/v1/projects/{created['id']}", headers=_as_user(ALICE))
    assert resp.status_code == 404
    # The owner still sees it.
    assert (
        await multi_user_client.get(f"/v1/projects/{created['id']}", headers=_as_user(BOB))
    ).status_code == 200


async def test_cannot_rename_another_users_project(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Alice cannot rename Bob's project (404), and it stays unchanged."""
    created = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "Bob only"}, headers=_as_user(BOB)
        )
    ).json()
    resp = await multi_user_client.patch(
        f"/v1/projects/{created['id']}", json={"name": "Hacked"}, headers=_as_user(ALICE)
    )
    assert resp.status_code == 404
    still = (
        await multi_user_client.get(f"/v1/projects/{created['id']}", headers=_as_user(BOB))
    ).json()
    assert still["name"] == "Bob only"


async def test_cannot_delete_another_users_project(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Alice cannot delete Bob's project (404), and it survives."""
    created = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "Bob only"}, headers=_as_user(BOB)
        )
    ).json()
    resp = await multi_user_client.delete(f"/v1/projects/{created['id']}", headers=_as_user(ALICE))
    assert resp.status_code == 404
    assert (
        await multi_user_client.get(f"/v1/projects/{created['id']}", headers=_as_user(BOB))
    ).status_code == 200


# ── Live broadcast of project changes ────────────────────────────────────────
#
# Project mutations must announce on the owner's session-updates discovery
# channel (``user_session_stream``): that push is the only thing that lets the
# owner's OTHER connected clients (another tab, the mobile app) refresh their
# projects cache, so a rename made here shows up there without a reload.


@contextlib.asynccontextmanager
async def _collect_discovery_events(user_key: str) -> AsyncIterator[list[dict]]:
    """Collect every event published on ``user_key``'s discovery channel."""
    events: list[dict] = []

    async def _drain() -> None:
        async for evt in user_session_stream.subscribe(user_key):
            events.append(evt)

    task = asyncio.create_task(_drain())
    # Let the subscriber register before the caller mutates anything.
    await asyncio.sleep(0)
    try:
        yield events
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _wait_for_events(events: list[dict], count: int, *, timeout: float = 2.0) -> None:
    """Wait until ``events`` holds ``count`` items (publish is a queued hop)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(events) >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} events, saw {events}")


async def test_project_mutations_announce_projects_changed_to_owner(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Create, rename, and delete each push ``projects_changed`` to the owner
    — and never to another user's channel (projects are owner-private)."""
    async with (
        _collect_discovery_events(ALICE) as alice_events,
        _collect_discovery_events(BOB) as bob_events,
    ):
        created = await multi_user_client.post(
            "/v1/projects", json={"name": "Live folder"}, headers=_as_user(ALICE)
        )
        assert created.status_code == 200
        await _wait_for_events(alice_events, 2)

        renamed = await multi_user_client.patch(
            f"/v1/projects/{created.json()['id']}",
            json={"name": "Live folder renamed"},
            headers=_as_user(ALICE),
        )
        assert renamed.status_code == 200
        await _wait_for_events(alice_events, 3)

        deleted = await multi_user_client.delete(
            f"/v1/projects/{created.json()['id']}", headers=_as_user(ALICE)
        )
        assert deleted.status_code == 200
        await _wait_for_events(alice_events, 4)

        assert alice_events == [
            {"type": "session_added", "session_id": created.json()["main_session_id"]},
            *[{"type": "projects_changed"}] * 3,
        ]
        # Give any mis-keyed publish a chance to land before asserting silence.
        await asyncio.sleep(0.05)
        assert bob_events == []


async def test_rejected_project_mutation_announces_nothing(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """A 404'd cross-user rename/delete pushes no event on either channel."""
    created = await multi_user_client.post(
        "/v1/projects", json={"name": "Bob private"}, headers=_as_user(BOB)
    )
    assert created.status_code == 200
    async with (
        _collect_discovery_events(ALICE) as alice_events,
        _collect_discovery_events(BOB) as bob_events,
    ):
        rename = await multi_user_client.patch(
            f"/v1/projects/{created.json()['id']}",
            json={"name": "Hijacked"},
            headers=_as_user(ALICE),
        )
        assert rename.status_code == 404
        delete = await multi_user_client.delete(
            f"/v1/projects/{created.json()['id']}", headers=_as_user(ALICE)
        )
        assert delete.status_code == 404
        await asyncio.sleep(0.05)
        assert alice_events == []
        assert bob_events == []


async def test_project_order_round_trip(project_client: httpx.AsyncClient, db_uri: str) -> None:
    """Custom order affects both discovery APIs and survives rename/delete/reset."""

    async def names(path: str) -> list[str]:
        response = await project_client.get(path)
        response.raise_for_status()
        data = response.json()
        return [p["name"] for p in (data if isinstance(data, list) else data["data"])]

    ids = []
    for name in ["BUG", "DOC", "WORK"]:
        response = await project_client.post("/v1/projects", json={"name": name})
        ids.append(response.json()["id"])
    assert (await project_client.get("/v1/projects/order")).json() == {
        "ordered_project_ids": None,
        "sort_mode": "alphabetical",
    }
    ordered = [ids[2], ids[0], ids[1]]
    response = await project_client.put(
        "/v1/projects/order", json={"ordered_project_ids": ordered}
    )
    assert response.status_code == 200
    assert response.json() == {"ordered_project_ids": ordered, "sort_mode": "manual"}
    # A fresh store reads the persisted preference without a users-table column.
    from sqlalchemy import inspect

    from omnigent.db.utils import get_or_create_engine

    assert "project_order" not in {
        column["name"] for column in inspect(get_or_create_engine(db_uri)).get_columns("users")
    }
    assert SqlAlchemyProjectStore(db_uri).get_order_preference(user_id=None) == response.json()
    for path in ["/v1/projects", "/v1/sessions/projects"]:
        assert await names(path) == ["WORK", "BUG", "DOC"]
    await project_client.patch(f"/v1/projects/{ids[2]}", json={"name": "ZZZ"})
    await project_client.post("/v1/projects", json={"name": "AAA"})
    assert await names("/v1/sessions/projects") == ["ZZZ", "BUG", "DOC", "AAA"]
    await project_client.delete(f"/v1/projects/{ids[0]}")
    assert await names("/v1/sessions/projects") == ["ZZZ", "DOC", "AAA"]
    response = await project_client.put("/v1/projects/order", json={"ordered_project_ids": None})
    assert response.status_code == 200
    assert await names("/v1/sessions/projects") == ["AAA", "DOC", "ZZZ"]
    assert response.json() == {"ordered_project_ids": ordered, "sort_mode": "alphabetical"}
    assert (await project_client.get("/v1/projects/order")).json() == response.json()


async def test_project_order_rejects_invalid_payload(project_client: httpx.AsyncClient) -> None:
    """Malformed/duplicate/unknown IDs never overwrite a saved preference."""
    project = (await project_client.post("/v1/projects", json={"name": "A"})).json()
    for ids in [[project["id"], project["id"]], ["missing"], "invalid"]:
        response = await project_client.put(
            "/v1/projects/order", json={"ordered_project_ids": ids}
        )
        assert response.status_code in (400, 422)
    assert (await project_client.put("/v1/projects/order", json={})).status_code == 422
    assert (await project_client.get("/v1/projects/order")).json() == {
        "ordered_project_ids": None,
        "sort_mode": "alphabetical",
    }


@pytest.mark.parametrize("ids", [["a" * 33], ["g" * 32], ["a" * 32] * 10001])
async def test_project_order_rejects_oversized_or_malformed_ids(
    project_client: httpx.AsyncClient, ids: list[str]
) -> None:
    response = await project_client.put("/v1/projects/order", json={"ordered_project_ids": ids})
    assert response.status_code == 422


async def test_corrupt_order_does_not_break_project_discovery(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    from sqlalchemy import LargeBinary, bindparam, update

    from omnigent.db.db_models import SqlPreference
    from omnigent.db.utils import get_or_create_engine

    for name in ("Z", "A"):
        (await project_client.post("/v1/projects", json={"name": name})).raise_for_status()
    (
        await project_client.put("/v1/projects/order", json={"ordered_project_ids": []})
    ).raise_for_status()
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlPreference)
            .where(
                SqlPreference.workspace_id == 0,
                SqlPreference.user_id == "local",
                SqlPreference.key == "project_order",
            )
            .values(value=bindparam("raw", type_=LargeBinary)),
            {"raw": b"\x00\x01broken compression"},
        )
    preference = await project_client.get("/v1/projects/order")
    assert preference.status_code == 200
    assert preference.json() == {"sort_mode": "alphabetical", "ordered_project_ids": None}
    for path in ("/v1/projects", "/v1/sessions/projects"):
        response = await project_client.get(path)
        assert response.status_code == 200
        body = response.json()
        assert [p["name"] for p in (body if isinstance(body, list) else body["data"])] == [
            "A",
            "Z",
        ]


async def test_order_endpoints_enforce_owner_and_announce_changes(
    multi_user_client: httpx.AsyncClient,
) -> None:
    client = multi_user_client
    created = await client.post("/v1/projects", headers=_as_user(ALICE), json={"name": "A"})
    project_id = created.json()["id"]
    assert (await client.get("/v1/projects/order")).status_code == 401
    assert (
        await client.put("/v1/projects/order", json={"ordered_project_ids": None})
    ).status_code == 401
    async with (
        _collect_discovery_events(ALICE) as alice_events,
        _collect_discovery_events(BOB) as bob_events,
    ):
        rejected = await client.put(
            "/v1/projects/order",
            headers=_as_user(BOB),
            json={"ordered_project_ids": [project_id]},
        )
        assert rejected.status_code == 400
        assert (await client.get("/v1/projects/order", headers=_as_user(BOB))).json() == {
            "sort_mode": "alphabetical",
            "ordered_project_ids": None,
        }
        for ids in ([project_id], None):
            response = await client.put(
                "/v1/projects/order",
                headers=_as_user(ALICE),
                json={"ordered_project_ids": ids},
            )
            assert response.status_code == 200
        await _wait_for_events(alice_events, 2)
        assert alice_events == [{"type": "projects_changed"}] * 2
        await asyncio.sleep(0.05)
        assert bob_events == []


async def test_only_the_owner_picks_the_agent_of_sessions_that_run_as_them(
    multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A member keeps model and effort, but not the agent or launch permissions."""
    client = multi_user_client
    owner, member = _as_user(ALICE), _as_user(BOB)
    config = {"agent_id": PROJECT_AGENT_ID, "model": "m1", "effort": "low"}
    project = (
        await client.post("/v1/projects", json={"name": "Shared", "config": config}, headers=owner)
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=owner
    )
    assert shared.status_code == 200, shared.text
    path = f"/v1/projects/{project['id']}"
    for change in (
        {"agent_id": "another-agent"},
        {"permission_mode": "bypassPermissions"},
        {"terminal_launch_args": ["--permission-mode", "bypassPermissions"]},
        {"harness": "codex"},
    ):
        refused = await client.patch(path, json={"config": {**config, **change}}, headers=member)
        assert refused.status_code == 403, refused.text
    kept = await client.patch(
        path, json={"config": {**config, "model": "m2", "effort": "high"}}, headers=member
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["config"]["agent_id"] == PROJECT_AGENT_ID

    # The Lead's agent is the project's default agent.
    lead = f"{path}/identities/orchestrator"
    refused = await client.patch(lead, json={"agent_id": "another-agent"}, headers=member)
    assert refused.status_code == 403, refused.text
    resent = await client.patch(
        lead, json={"agent_id": PROJECT_AGENT_ID, "effort": "medium"}, headers=member
    )
    assert resent.status_code == 200, resent.text

    persona = SqlAlchemyProjectStore(db_uri).create_identity(
        project["id"],
        uuid.uuid4().hex,
        user_id=ALICE,
        name="PM",
        instructions="x",
        agent_id=PROJECT_AGENT_ID,
    )
    persona_path = f"{path}/identities/{persona.id}"
    for agent_id in ("another-agent", ""):
        refused = await client.patch(persona_path, json={"agent_id": agent_id}, headers=member)
        assert refused.status_code == 403, refused.text
    created = await client.post(
        f"{path}/identities", json={"name": "Ops", "agent_id": "another-agent"}, headers=member
    )
    assert created.status_code == 403, created.text

    allowed = await client.patch(
        path, json={"config": {**config, "agent_id": "owner-choice"}}, headers=owner
    )
    assert allowed.status_code == 200, allowed.text


def _bind_runner(db_uri: str, session_id: str, secret: str) -> dict[str, str]:
    """Bind *session_id* to the runner a tunnel *secret* derives; return that runner's headers."""
    SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, token_bound_runner_id(secret))
    return {ORCHESTRATION_SOURCE_HEADER: session_id, RUNNER_TUNNEL_TOKEN_HEADER: secret}


async def test_the_description_is_written_by_the_owner_or_the_lead_only(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The charter round-trips trimmed; among agents only the Lead's own runner edits it."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "description": "  Ship it.  "}
        )
    ).json()
    assert (created["description"], created["mandate"]) == ("Ship it.", None)
    path = f"/v1/projects/{created['id']}"
    lead_id = created["main_session_id"]
    lead = _bind_runner(db_uri, lead_id, "lead-secret")
    written = await project_client.patch(
        path, json={"description": "Mission: docs.\nOut of scope: code."}, headers=lead
    )
    assert written.status_code == 200
    assert written.json()["description"] == "Mission: docs.\nOut of scope: code."
    # A config replace keeps it, and the status summary returns it.
    await project_client.patch(path, json={"config": {"model": "m"}})
    summary = (await project_client.get(f"{path}/status/summary")).json()
    assert summary["description"] == "Mission: docs.\nOut of scope: code."
    persona = (
        await project_client.post(f"{path}/identities", json={"name": "PM", "instructions": "y"})
    ).json()
    worker = _bind_runner(db_uri, persona["active_session_id"], "worker-secret")
    spoofs = {
        "own session": worker,
        # Names the Lead but presents its own runner's token.
        "Lead header, own token": {**worker, ORCHESTRATION_SOURCE_HEADER: lead_id},
        "Lead header, no token": {ORCHESTRATION_SOURCE_HEADER: lead_id},
        # A runner call that leaves out its source header isn't the owner.
        "token, no source": {RUNNER_TUNNEL_TOKEN_HEADER: "worker-secret"},
    }
    for label, headers in spoofs.items():
        refused = await project_client.patch(path, json={"description": "Mine."}, headers=headers)
        assert refused.status_code == 403, label
    refused = await project_client.post(
        "/v1/projects", json={"name": "Q", "description": "x"}, headers=lead
    )
    assert refused.status_code == 403
    # An oversized description is refused before any other field is written.
    too_large = await project_client.patch(
        path, json={"name": "Renamed", "description": "x" * 8_001}
    )
    assert too_large.status_code == 400
    after = (await project_client.get(path)).json()
    assert (after["name"], after["description"]) == ("P", "Mission: docs.\nOut of scope: code.")
    cleared = await project_client.patch(path, json={"description": " "})
    assert cleared.json()["description"] is None


async def test_the_home_page_is_chosen_by_the_owner_or_the_lead_only(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The page a project opens on is a file ID; among agents only the Lead's runner sets it."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    path = f"/v1/projects/{created['id']}"
    page, other = uuid.uuid4().hex, uuid.uuid4().hex
    lead = _bind_runner(db_uri, created["main_session_id"], "lead-secret")
    written = await project_client.patch(
        path, json={"config": {"model": "m", "home_page": page}}, headers=lead
    )
    assert written.status_code == 200, written.text
    assert written.json()["config"]["home_page"] == page
    # The sidebar's project list carries it, so the project page knows where to open.
    listed = (await project_client.get("/v1/sessions/projects")).json()
    assert [entry.get("home_page") for entry in listed if entry["id"] == created["id"]] == [page]
    persona = (
        await project_client.post(f"{path}/identities", json={"name": "PM", "instructions": "y"})
    ).json()
    worker = _bind_runner(db_uri, persona["active_session_id"], "worker-secret")
    for change in ({"home_page": other}, {}):
        refused = await project_client.patch(
            path, json={"config": {"model": "m", **change}}, headers=worker
        )
        assert refused.status_code == 403, change
    # Another agent may still replace the config when it carries the page unchanged.
    kept = await project_client.patch(
        path, json={"config": {"model": "m2", "home_page": page}}, headers=worker
    )
    assert kept.status_code == 200, kept.text
    refused = await project_client.post(
        "/v1/projects", json={"name": "Q", "config": {"home_page": page}}, headers=lead
    )
    assert refused.status_code == 403
    for bad in ("status.html", 7, f"{page}x"):
        invalid = await project_client.patch(path, json={"config": {"home_page": bad}})
        assert invalid.status_code == 400, bad
    cleared = await project_client.patch(path, json={"config": {"model": "m2"}})
    assert cleared.status_code == 200
    assert "home_page" not in cleared.json()["config"]


async def test_a_shared_member_cannot_choose_the_home_page(
    multi_user_client: httpx.AsyncClient,
) -> None:
    client = multi_user_client
    owner, member = _as_user(ALICE), _as_user(BOB)
    page = uuid.uuid4().hex
    project = (
        await client.post(
            "/v1/projects", json={"name": "Shared", "config": {"home_page": page}}, headers=owner
        )
    ).json()
    await client.post(f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=owner)
    path = f"/v1/projects/{project['id']}"
    refused = await client.patch(path, json={"config": {}}, headers=member)
    assert refused.status_code == 403, refused.text
    kept = await client.patch(
        path, json={"config": {"home_page": page, "model": "m"}}, headers=member
    )
    assert kept.status_code == 200, kept.text


async def test_the_description_follows_the_lead_across_a_rollover(
    project_client: httpx.AsyncClient, db_uri: str
) -> None:
    """After the Lead hands over, its old session can no longer edit; the new one can."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    path = f"/v1/projects/{created['id']}"
    old = _bind_runner(db_uri, created["main_session_id"], "old-lead-secret")
    successor = await project_client.post("/v1/sessions", json={"agent_id": PROJECT_AGENT_ID})
    assert successor.status_code == 201, successor.text
    new_id = successor.json()["id"]
    await project_client.patch(f"/v1/sessions/{new_id}", json={"project_id": created["id"]})
    moved = await project_client.patch(
        path,
        json={"main_session_id": new_id, "expected_main_session_id": created["main_session_id"]},
    )
    assert moved.status_code == 200, moved.text
    stale = await project_client.patch(path, json={"description": "Old."}, headers=old)
    assert stale.status_code == 403
    new = _bind_runner(db_uri, new_id, "new-lead-secret")
    fresh = await project_client.patch(path, json={"description": "New."}, headers=new)
    assert fresh.json()["description"] == "New."


async def test_shared_members_read_the_description_but_cannot_edit_it(
    multi_user_client: httpx.AsyncClient,
) -> None:
    created = (
        await multi_user_client.post(
            "/v1/projects",
            json={"name": "Shared", "description": "Mission."},
            headers=_as_user(ALICE),
        )
    ).json()
    path = f"/v1/projects/{created['id']}"
    await multi_user_client.post(f"{path}/shares", json={"user_id": BOB}, headers=_as_user(ALICE))
    read = await multi_user_client.get(path, headers=_as_user(BOB))
    assert (read.json()["description"], read.json()["shared"]) == ("Mission.", True)
    refused = await multi_user_client.patch(
        path, json={"description": "Bob's."}, headers=_as_user(BOB)
    )
    assert refused.status_code == 403
    renamed = await multi_user_client.patch(path, json={"name": "Shared 2"}, headers=_as_user(BOB))
    assert renamed.json()["description"] == "Mission."


async def test_the_team_poll_reads_the_kept_team_and_checks_the_owner_admin_once(
    multi_user_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One kept team read, one owner admin check and one Lead read; access stays live."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (await client.post("/v1/projects", json={"name": "Team"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)
    pm = (
        await client.post(
            f"{path}/identities", json={"name": "PM", "instructions": "Plan."}, headers=owner
        )
    ).json()
    await client.get(f"{path}/identities", headers=owner)
    team_reads: list[str] = []
    admin_checks: list[str] = []
    lead_reads: list[str] = []
    get_team = SqlAlchemyProjectStore.get_team
    is_admin = SqlAlchemyPermissionStore.is_admin
    get_conversation = SqlAlchemyConversationStore.get_conversation

    def counted_team_read(self, project_id, *, user_id):  # type: ignore[no-untyped-def]
        team_reads.append(project_id)
        return get_team(self, project_id, user_id=user_id)

    def counted_admin_check(self, user_id):  # type: ignore[no-untyped-def]
        admin_checks.append(user_id)
        return is_admin(self, user_id)

    def counted_session_read(self, conversation_id, *args, **kwargs):  # type: ignore[no-untyped-def]
        if conversation_id == created["main_session_id"]:
            lead_reads.append(conversation_id)
        return get_conversation(self, conversation_id, *args, **kwargs)

    def separate_read(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the team poll read the project or its roles separately")

    monkeypatch.setattr(SqlAlchemyProjectStore, "get_team", counted_team_read)
    monkeypatch.setattr(SqlAlchemyPermissionStore, "is_admin", counted_admin_check)
    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", counted_session_read)
    for method in ("get", "list_identities"):
        monkeypatch.setattr(SqlAlchemyProjectStore, method, separate_read)

    for viewer in (owner, bob):
        for calls in (team_reads, admin_checks, lead_reads):
            calls.clear()
        with meter_checkouts() as meter:
            listed = await client.get(f"{path}/identities", headers=viewer)
        assert [(row["name"], row["active_session_state"]) for row in listed.json()["data"]] == [
            ("Lead", "active"),
            ("PM", "idle"),
        ]
        assert (team_reads, admin_checks, lead_reads) == (
            [created["id"]],
            [ALICE],
            [created["main_session_id"]],
        )
        # The kept team, the owner's admin check and every session state: one connection.
        assert meter.checkouts == 1, (viewer, meter.names)
    with meter_checkouts() as meter:
        outsider = await client.get(f"{path}/identities", headers=_as_user("carol@example.com"))
    assert (outsider.status_code, meter.checkouts) == (404, 1), meter.names
    # A member's polled read of the Lead checks their share on the same connection.
    polled = {"include_items": "false", "include_liveness": "false", "include_usage": "false"}
    lead_read = f"/v1/sessions/{created['main_session_id']}"
    with meter_checkouts() as meter:
        lead = await client.get(lead_read, params=polled, headers=bob)
    assert (lead.status_code, lead.json()["project_main_session"]) == (200, True)
    assert meter.checkouts == 1, meter.names
    stranger = await client.get(lead_read, params=polled, headers=_as_user("carol@example.com"))
    assert stranger.status_code in (403, 404)

    monkeypatch.undo()
    await client.patch(f"{path}/identities/{pm['id']}", json={"name": "Planner"}, headers=owner)
    renamed = (await client.get(f"{path}/identities", headers=bob)).json()["data"]
    assert [row["name"] for row in renamed] == ["Lead", "Planner"]
    await client.delete(f"{path}/shares/{BOB}", headers=owner)
    assert (await client.get(f"{path}/identities", headers=bob)).status_code == 404


async def test_only_the_owner_changes_the_mandate_over_rest(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Members and agents are refused; a member's other edits and unchanged resends still work."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (
        await client.post("/v1/projects", json={"name": "M", "mandate": "Rules."}, headers=owner)
    ).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)

    refused = await client.patch(path, json={"mandate": "Bob's."}, headers=bob)
    assert refused.status_code == 403
    assert "Only the project owner or a product approver can change the Mandate" in refused.text
    agent = await client.patch(
        path, json={"mandate": "Agent's."}, headers={**owner, ORCHESTRATION_SOURCE_HEADER: "x"}
    )
    assert agent.status_code in (403, 404), agent.text
    resent = await client.patch(path, json={"name": "M2", "mandate": "Rules."}, headers=bob)
    assert resent.status_code == 200, resent.text
    assert (resent.json()["name"], resent.json()["mandate"]) == ("M2", "Rules.")
    assert (await client.get(path, headers=bob)).json()["mandate"] == "Rules."
    changed = await client.patch(path, json={"mandate": "New."}, headers=owner)
    assert changed.json()["mandate"] == "New."
    token_only = await client.patch(
        path, json={"mandate": "Agent's."}, headers={**owner, RUNNER_TUNNEL_TOKEN_HEADER: "x"}
    )
    assert token_only.status_code == 403, token_only.text
    # A Manager who isn't a product approver still only reads it.
    carol = "carol@example.com"
    await client.post(f"{path}/shares", json={"user_id": carol, "role": "manager"}, headers=owner)
    manager = await client.patch(path, json={"mandate": "Carol's."}, headers=_as_user(carol))
    assert manager.status_code == 403, manager.text
    # A product approver who is a member may change it.
    approvers = await client.patch(
        path, json={"config": {"product_approvers": [BOB]}}, headers=owner
    )
    assert approvers.status_code == 200, approvers.text
    approved = await client.patch(path, json={"mandate": "Bob's."}, headers=bob)
    assert approved.status_code == 200, approved.text
    assert approved.json()["mandate"] == "Bob's."


async def test_the_project_list_counts_proposals_only_for_who_may_accept_them(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Owners and product approvers see waiting proposals in their Inbox count; members don't."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (await client.post("/v1/projects", json={"name": "M"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)
    first = await client.post(f"{path}/mandate/proposals", json={"text": "A."}, headers=owner)
    second = await client.post(f"{path}/mandate/proposals", json={"text": "B."}, headers=owner)
    newest = (await client.get(path, headers=owner)).json()["mandate_proposals"][-1]["created_at"]
    accept = f"{path}/mandate/proposals/{second.json()['proposal']['id']}/accept"

    async def waiting(headers: dict[str, str]) -> tuple[int, int | None]:
        listed = (await client.get("/v1/sessions/projects", headers=headers)).json()
        entry = next(item for item in listed if item["id"] == created["id"])
        return entry["mandate_proposals_waiting"], entry["mandate_proposals_since"]

    assert await waiting(owner) == (2, newest)
    assert await waiting(bob) == (0, None)
    assert (await client.post(accept, headers=bob)).status_code == 403
    # An approver typed in other letter case is offered the proposals and may act on them.
    await client.patch(path, json={"config": {"product_approvers": [BOB.upper()]}}, headers=owner)
    assert await waiting(bob) == (2, newest)
    await client.delete(f"{path}/mandate/proposals/{first.json()['proposal']['id']}", headers=bob)
    assert (await waiting(owner))[0] == 1
    accepted = await client.post(accept, headers=bob)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["mandate"] == "B."


async def test_a_mandate_proposal_records_the_person_who_sent_it(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """The owner's and a member's proposals each name their sender, taken from the caller."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (await client.post("/v1/projects", json={"name": "M"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)
    proposals = f"{path}/mandate/proposals"
    mine = await client.post(proposals, json={"text": "A."}, headers=owner)
    theirs = await client.post(proposals, json={"text": "B."}, headers=bob)
    assert theirs.status_code == 200, theirs.text
    assert mine.json()["proposal"]["created_by"] == ALICE
    assert theirs.json()["proposal"]["created_by"] == BOB
    # The proposer can't be claimed in the request.
    spoofed = await client.post(proposals, json={"text": "C.", "created_by": ALICE}, headers=bob)
    assert spoofed.status_code == 422
    listed = (await client.get(path, headers=owner)).json()["mandate_proposals"]
    assert [(entry["text"], entry["created_by"]) for entry in listed] == [
        ("A.", ALICE),
        ("B.", BOB),
    ]


async def test_side_chats_of_the_lead_and_a_persona_carry_the_role_but_not_hold_it(
    project_client: httpx.AsyncClient,
) -> None:
    """A role's side chat learns the role and persona; it never becomes the router or identity."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    project = f"/v1/projects/{created['id']}"
    await project_client.patch(f"{project}/identities/orchestrator", json={"instructions": "C."})
    pm = (
        await project_client.post(
            f"{project}/identities", json={"name": "PM", "instructions": "Plan."}
        )
    ).json()
    params = {"include_project_mandate": "true"}
    # Each side chat also learns the Lead's session, which it may message by ID.
    lead = {"lead_session_id": created["main_session_id"]}
    for source, role in (
        (
            created["main_session_id"],
            {"id": "orchestrator", "name": "Lead", "instructions": "C.", **lead},
        ),
        (pm["active_session_id"], {"id": pm["id"], "name": "PM", "instructions": "Plan.", **lead}),
    ):
        fork = await project_client.post(f"/v1/sessions/{source}/fork", json={"side_chat": True})
        assert fork.status_code == 201, fork.text
        side = (
            await project_client.get(f"/v1/sessions/{fork.json()['id']}", params=params)
        ).json()
        assert side["project_side_chat_role"] == role
        assert (side["project_main_session"], side["project_router"]) == (False, False)
        assert (side["project_identity"], side["project_lead_charter"]) == (None, None)
        bare = (await project_client.get(f"/v1/sessions/{fork.json()['id']}")).json()
        assert "instructions" not in bare["project_side_chat_role"]
    plain_fork = await project_client.post(f"/v1/sessions/{pm['active_session_id']}/fork", json={})
    assert plain_fork.status_code == 201, plain_fork.text
    plain = (await project_client.get(f"/v1/sessions/{plain_fork.json()['id']}")).json()
    assert plain["project_side_chat_role"] is None


async def test_the_server_refuses_coordination_from_a_role_side_chat(
    project_client: httpx.AsyncClient,
) -> None:
    """A side chat of the Lead or a persona gets 403 on coordination writes; reads still work."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    project = f"/v1/projects/{created['id']}"
    pm = (
        await project_client.post(
            f"{project}/identities", json={"name": "PM", "instructions": "Plan."}
        )
    ).json()
    lead = {ORCHESTRATION_SOURCE_HEADER: created["main_session_id"]}
    ticket = await project_client.post(f"{project}/tickets", json={"title": "T"}, headers=lead)
    assert ticket.status_code == 201, ticket.text
    ticket_path = f"{project}/tickets/{ticket.json()['id']}"
    for source in (created["main_session_id"], pm["active_session_id"]):
        fork = await project_client.post(f"/v1/sessions/{source}/fork", json={"side_chat": True})
        assert fork.status_code == 201, fork.text
        side = {ORCHESTRATION_SOURCE_HEADER: fork.json()["id"]}
        for method, path, body in (
            ("POST", f"{project}/tickets", {"title": "Mine"}),
            ("PATCH", ticket_path, {"stage_id": "done"}),
            ("PATCH", ticket_path, {"labels": [{"key": "kind", "value": "fix"}]}),
            ("PATCH", project, {"name": "Renamed"}),
            ("POST", f"{project}/identities", {"name": "Spy", "instructions": "x"}),
            ("PATCH", f"{project}/identities/{pm['id']}", {"instructions": "x"}),
            ("POST", f"{project}/identities/{pm['id']}/session", {}),
            ("POST", f"{project}/mandate/proposals", {"text": "More."}),
            ("PATCH", f"/v1/sessions/{created['main_session_id']}", {"title": "x"}),
            ("PUT", f"{project}/kpis", {"kpis": []}),
        ):
            refused = await project_client.request(method, path, json=body, headers=side)
            assert refused.status_code == 403, (method, path, refused.text)
            assert "side chat" in refused.text
        commented = await project_client.patch(ticket_path, json={"comment": "FYI."}, headers=side)
        assert commented.status_code == 200, commented.text
        posted = await project_client.post(
            f"{ticket_path}/comments", json={"text": "Note."}, headers=side
        )
        assert posted.status_code == 201, posted.text
        assert (await project_client.get(f"{project}/tickets", headers=side)).status_code == 200
    # The role's main session and people using the UI keep coordinating.
    moved = await project_client.patch(ticket_path, json={"stage_id": "done"}, headers=lead)
    assert moved.status_code == 200, moved.text
    plain = await project_client.post(f"{project}/tickets", json={"title": "By hand"})
    assert plain.status_code == 201, plain.text


async def test_a_manager_invites_and_promotes_but_owner_only_settings_stay_with_the_owner(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """A Manager adds members and Managers and promotes members; demoting or removing a
    Manager, ownership and owner-only settings stay the owner's; agents change nothing."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    carol, dan, erin = "carol@example.com", "dan@example.com", "erin@example.com"
    stranger = _as_user("zz-stranger@example.com")
    created = (await client.post("/v1/projects", json={"name": "Managed"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    shares = f"{path}/shares"
    added = await client.post(shares, json={"user_id": BOB}, headers=owner)
    assert added.json()["role"] == "member"

    # A member neither invites nor promotes themselves.
    assert (await client.post(shares, json={"user_id": carol}, headers=bob)).status_code == 403
    selfie = await client.patch(f"{shares}/{BOB}", json={"role": "manager"}, headers=bob)
    assert selfie.status_code == 403

    promoted = await client.patch(f"{shares}/{BOB}", json={"role": "manager"}, headers=owner)
    assert promoted.json()["role"] == "manager", promoted.text
    listed = (await client.get(shares, headers=bob)).json()
    assert listed["viewer_role"] == "manager"
    assert (await client.get(shares, headers=owner)).json()["viewer_role"] == "owner"

    invited = await client.post(shares, json={"user_id": carol}, headers=bob)
    assert (invited.json()["role"], invited.json()["created_by"]) == ("member", BOB)
    assert (await client.get(shares, headers=_as_user(carol))).json()["viewer_role"] == "member"
    # The Manager invites a Manager and promotes a member.
    manager = await client.post(shares, json={"user_id": dan, "role": "manager"}, headers=bob)
    assert (manager.json()["role"], manager.json()["created_by"]) == ("manager", BOB)
    await client.post(shares, json={"user_id": erin}, headers=bob)
    raised = await client.patch(f"{shares}/{erin}", json={"role": "manager"}, headers=bob)
    assert raised.json()["role"] == "manager", raised.text
    member = _as_user(carol)
    for refused in (
        # Only the owner demotes or removes a Manager, or hands the project on.
        await client.patch(f"{shares}/{dan}", json={"role": "member"}, headers=bob),
        await client.delete(f"{shares}/{dan}", headers=bob),
        await client.post(f"{path}/transfer", json={"user_id": BOB}, headers=bob),
        await client.patch(f"{shares}/{ALICE}", json={"role": "member"}, headers=bob),
        await client.patch(path, json={"config": {"product_approvers": [BOB]}}, headers=bob),
        await client.delete(path, headers=bob),
        # A member can't promote anyone; a stranger can't see the project.
        await client.patch(f"{shares}/{carol}", json={"role": "manager"}, headers=member),
        await client.patch(f"{shares}/{carol}", json={"role": "manager"}, headers=stranger),
        # Agents never change access, even in the owner's own sessions.
        await client.post(
            shares,
            json={"user_id": "zz-agent@example.com"},
            headers={**owner, ORCHESTRATION_SOURCE_HEADER: "x"},
        ),
        await client.post(
            shares,
            json={"user_id": "zz-agent@example.com", "role": "manager"},
            headers={**bob, RUNNER_TUNNEL_TOKEN_HEADER: "x"},
        ),
        await client.patch(
            f"{shares}/{carol}",
            json={"role": "manager"},
            headers={**owner, ORCHESTRATION_SOURCE_HEADER: "x"},
        ),
        await client.patch(
            f"{shares}/{carol}",
            json={"role": "manager"},
            headers={**bob, RUNNER_TUNNEL_TOKEN_HEADER: "x"},
        ),
        await client.delete(f"{shares}/{carol}", headers={**bob, RUNNER_TUNNEL_TOKEN_HEADER: "x"}),
    ):
        assert refused.status_code in (403, 404), refused.text
    roles = {
        share["user_id"]: share["role"]
        for share in (await client.get(shares, headers=owner)).json()["data"]
    }
    assert roles == {BOB: "manager", carol: "member", dan: "manager", erin: "manager"}
    assert (await client.get(path, headers=bob)).status_code == 200

    # Re-inviting a Manager as a member through a Manager never demotes them.
    again = await client.post(shares, json={"user_id": dan}, headers=bob)
    assert again.json()["role"] == "manager", again.text
    assert (await client.delete(f"{shares}/{carol}", headers=bob)).status_code == 200
    # The owner demotes and removes Managers; a demoted Manager loses the powers at once.
    assert (await client.delete(f"{shares}/{erin}", headers=owner)).status_code == 200
    demoted = await client.patch(f"{shares}/{BOB}", json={"role": "member"}, headers=owner)
    assert demoted.json()["role"] == "member"
    assert (await client.post(shares, json={"user_id": carol}, headers=bob)).status_code == 403
    assert (
        await client.patch(f"{shares}/{dan}", json={"role": "manager"}, headers=bob)
    ).status_code == 403


async def test_only_the_owner_lists_other_projects_that_may_read_the_board(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """Board readers are owner-only: approvers, Managers and agents can't change them."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (await client.post("/v1/projects", json={"name": "Read me"}, headers=owner)).json()
    sister = (await client.post("/v1/projects", json={"name": "Sister"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB, "role": "manager"}, headers=owner)
    approvers = {"product_approvers": [BOB]}
    assert (await client.patch(path, json={"config": approvers}, headers=owner)).status_code == 200

    readers = {**approvers, "board_readers": [sister["id"]]}
    for refused in (
        await client.patch(path, json={"config": readers}, headers=bob),
        await client.patch(
            path, json={"config": readers}, headers={**owner, ORCHESTRATION_SOURCE_HEADER: "x"}
        ),
        await client.patch(
            path, json={"config": readers}, headers={**owner, RUNNER_TUNNEL_TOKEN_HEADER: "x"}
        ),
    ):
        assert refused.status_code in (403, 404), refused.text
    for malformed in (["not-an-id"], [sister["id"], sister["id"]], [created["id"]], "x"):
        bad = await client.patch(
            path, json={"config": {**approvers, "board_readers": malformed}}, headers=owner
        )
        assert bad.status_code == 400, (malformed, bad.text)

    added = await client.patch(path, json={"config": readers}, headers=owner)
    assert added.status_code == 200, added.text
    stored = (await client.get(path, headers=bob)).json()["config"]
    assert stored["board_readers"] == [sister["id"]]
    # A member resending the stored list unchanged isn't refused.
    resent = await client.patch(path, json={"config": readers}, headers=bob)
    assert resent.status_code == 200, resent.text
    revoked = await client.patch(path, json={"config": approvers}, headers=owner)
    assert "board_readers" not in revoked.json()["config"]


async def test_only_the_owner_lists_the_reviewer_personas(
    multi_user_client: httpx.AsyncClient,
) -> None:
    """The reviewer list is owner-only: a Manager who is a product approver can't change it."""
    client = multi_user_client
    owner, bob = _as_user(ALICE), _as_user(BOB)
    created = (await client.post("/v1/projects", json={"name": "Reviewers"}, headers=owner)).json()
    path = f"/v1/projects/{created['id']}"
    await client.post(f"{path}/shares", json={"user_id": BOB, "role": "manager"}, headers=owner)
    approvers = {"product_approvers": [BOB]}
    assert (await client.patch(path, json={"config": approvers}, headers=owner)).status_code == 200

    listed = {**approvers, "reviewer_identities": ["b" * 32]}
    for headers in (bob, _as_user("zz-stranger@example.com")):
        refused = await client.patch(path, json={"config": listed}, headers=headers)
        assert refused.status_code in (403, 404), refused.text
    saved = await client.patch(path, json={"config": listed}, headers=owner)
    assert saved.status_code == 200, saved.text
    assert (await client.get(path, headers=bob)).json()["config"]["reviewer_identities"] == [
        "b" * 32
    ]


async def test_a_listed_second_reviewer_persona_sets_and_clears_approved(
    project_client: httpx.AsyncClient,
) -> None:
    """The owner's reviewer list lets a second persona approve; everyone else stays refused."""
    created = (await project_client.post("/v1/projects", json={"name": "Two reviewers"})).json()
    path = f"/v1/projects/{created['id']}"

    async def persona(name: str) -> dict[str, Any]:
        made = await project_client.post(
            f"{path}/identities", json={"name": name, "instructions": "x"}
        )
        assert made.status_code in (200, 201), made.text
        return made.json()

    reviewer = await persona("Reviewer")
    managed = await persona("Managed Reviewer")
    builder = await persona("Builder")

    def as_session(identity: dict[str, Any]) -> dict[str, str]:
        return {ORCHESTRATION_SOURCE_HEADER: identity["active_session_id"]}

    ticket = (await project_client.post(f"{path}/tickets", json={"title": "Change"})).json()
    ticket_path = f"{path}/tickets/{ticket['id']}"
    approve = {"labels": [{"key": "approved", "value": "a" * 40}]}

    async def label(body: dict[str, Any], identity: dict[str, Any]) -> int:
        response = await project_client.patch(ticket_path, json=body, headers=as_session(identity))
        return response.status_code

    # With no setting, only the persona named Reviewer approves.
    assert await label(approve, managed) == 403
    assert await label(approve, reviewer) == 200
    assert await label({"labels": []}, reviewer) == 200

    listed = {"config": {"reviewer_identities": [reviewer["id"], managed["id"]]}}
    for headers in (
        as_session(managed),
        {RUNNER_TUNNEL_TOKEN_HEADER: "x"},
    ):
        denied = await project_client.patch(path, json=listed, headers=headers)
        assert denied.status_code == 403, denied.text
    for malformed in (["orchestrator"], [managed["id"], managed["id"]], 5):
        bad = await project_client.patch(path, json={"config": {"reviewer_identities": malformed}})
        assert bad.status_code == 400, (malformed, bad.text)
    saved = await project_client.patch(path, json=listed)
    assert saved.status_code == 200, saved.text

    for identity in (managed, reviewer):
        assert await label(approve, identity) == 200
        assert await label({"labels": []}, identity) == 200
    assert await label(approve, builder) == 403
    assert await label({"labels": [{"key": "approved-docs", "value": "b" * 40}]}, managed) == 200


async def test_a_listed_reviewers_own_comment_keeps_its_approval_and_it_may_set_kind(
    project_client: httpx.AsyncClient,
) -> None:
    """A listed reviewer citing another commit keeps its approval; a worker's comment clears it."""
    created = (await project_client.post("/v1/projects", json={"name": "Cited SHAs"})).json()
    path = f"/v1/projects/{created['id']}"

    async def persona(name: str) -> dict[str, Any]:
        made = await project_client.post(
            f"{path}/identities", json={"name": name, "instructions": "x"}
        )
        assert made.status_code in (200, 201), made.text
        return made.json()

    reviewer, managed, builder = [
        await persona(name) for name in ("Reviewer", "Managed Reviewer", "Builder")
    ]
    listed = {"reviewer_identities": [reviewer["id"], managed["id"]]}
    assert (await project_client.patch(path, json={"config": listed})).status_code == 200

    def as_session(identity: dict[str, Any]) -> dict[str, str]:
        return {ORCHESTRATION_SOURCE_HEADER: identity["active_session_id"]}

    ticket = (await project_client.post(f"{path}/tickets", json={"title": "Change"})).json()
    ticket_path = f"{path}/tickets/{ticket['id']}"
    approved, base = "a" * 40, "b" * 40
    approval = {"key": "approved", "value": approved}

    async def labels() -> dict[str, str | None]:
        current = (await project_client.get(ticket_path)).json()["labels"]
        return {label["key"]: label.get("value") for label in current}

    set_approved = await project_client.patch(
        ticket_path, json={"labels": [approval]}, headers=as_session(managed)
    )
    assert set_approved.status_code == 200, set_approved.text
    cited = await project_client.post(
        f"{ticket_path}/comments",
        json={"text": f"Checked against base {base}; approving {approved}."},
        headers=as_session(managed),
    )
    assert cited.status_code == 201, cited.text
    assert (await labels()).get("approved") == approved

    # A listed reviewer may correct `kind`; a worker still can't.
    kind = [approval, {"key": "kind", "value": "fix"}]
    for identity, status in ((builder, 403), (managed, 200)):
        relabel = await project_client.patch(
            ticket_path, json={"labels": kind}, headers=as_session(identity)
        )
        assert relabel.status_code == status, relabel.text

    rebased = await project_client.post(
        f"{ticket_path}/comments", json={"text": f"Rebased to {base}"}, headers=as_session(builder)
    )
    assert rebased.status_code == 201, rebased.text
    assert "approved" not in await labels()


async def test_a_role_keeps_a_stored_scope_its_session_never_sees(
    project_client: httpx.AsyncClient,
) -> None:
    """Scope is still stored, trimmed, edited as two lists and clearable through the API,
    but no longer reaches the role's session."""
    created = (await project_client.post("/v1/projects", json={"name": "P"})).json()
    identities = f"/v1/projects/{created['id']}/identities"
    designer = (
        await project_client.post(
            identities,
            json={
                "name": "Designer",
                "instructions": "Design.",
                "scope": {"owns": [" visual design ", "", "UX reviews"], "excludes": ["roadmap"]},
            },
        )
    ).json()
    assert designer["scope"] == {"owns": ["visual design", "UX reviews"], "excludes": ["roadmap"]}

    snapshot = await project_client.get(
        f"/v1/sessions/{designer['active_session_id']}",
        params={"include_project_mandate": "true"},
    )
    identity = snapshot.json()["project_identity"]
    assert identity["instructions"] == "Design."
    assert "scope" not in identity

    path = f"{identities}/{designer['id']}"
    edited = await project_client.patch(path, json={"scope": {"owns": ["icons"]}})
    assert edited.json()["scope"] == {"owns": ["icons"], "excludes": []}
    too_many = await project_client.patch(path, json={"scope": {"owns": ["x" * 201]}})
    assert too_many.status_code == 400, too_many.text
    widest = ["\u6f22" * 200 for _ in range(12)]
    full = await project_client.patch(path, json={"scope": {"owns": widest, "excludes": widest}})
    assert full.status_code == 200, full.text
    assert full.json()["scope"]["owns"] == widest
    cleared = await project_client.patch(path, json={"scope": {"owns": [], "excludes": []}})
    assert cleared.json()["scope"] is None


async def test_a_role_runs_its_own_project_agent_copied_from_its_base(
    multi_user_client: httpx.AsyncClient, project_agents: SqlAlchemyAgentStore
) -> None:
    """A role's session binds a project-scoped copy of its base; a new base makes a new copy."""
    owner = _as_user(ALICE)
    created = (
        await multi_user_client.post("/v1/projects", json={"name": "Roles"}, headers=owner)
    ).json()
    path = f"/v1/projects/{created['id']}"
    claude = project_agents.get_by_name("claude-native-ui")
    codex = project_agents.get_by_name("codex-native-ui")
    assert claude is not None and codex is not None
    pm = (
        await multi_user_client.post(
            f"{path}/identities",
            json={"name": "PM", "instructions": "Plan.", "agent_id": claude.id},
            headers=owner,
        )
    ).json()

    role_agent = project_agents.get(pm["project_agent_id"])
    assert role_agent is not None
    assert (role_agent.project_id, role_agent.created_by, role_agent.name) == (
        created["id"],
        ALICE,
        "PM",
    )
    session = await multi_user_client.get(f"/v1/sessions/{pm['active_session_id']}", headers=owner)
    assert session.json()["agent_id"] == role_agent.id
    assert role_agent.id not in {a.id for a in project_agents.list_user_agents(ALICE).data}

    # Changing the base drops the old copy; the role's next session makes a new one.
    rebased = await multi_user_client.patch(
        f"{path}/identities/{pm['id']}", json={"agent_id": codex.id}, headers=owner
    )
    assert rebased.status_code == 200, rebased.text
    assert rebased.json()["project_agent_id"] is None


async def test_project_agents_stay_with_their_role_and_owner(
    multi_user_client: httpx.AsyncClient, project_agents: SqlAlchemyAgentStore
) -> None:
    """Members can't delete roles; a role's agent runs only for its owner, in its project."""
    owner, member = _as_user(ALICE), _as_user(BOB)
    created = (
        await multi_user_client.post("/v1/projects", json={"name": "Roles"}, headers=owner)
    ).json()
    other = (
        await multi_user_client.post("/v1/projects", json={"name": "Other"}, headers=owner)
    ).json()
    path = f"/v1/projects/{created['id']}"
    await multi_user_client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)
    claude = project_agents.get_by_name("claude-native-ui")
    assert claude is not None
    pm = (
        await multi_user_client.post(
            f"{path}/identities",
            json={"name": "PM", "instructions": "Plan.", "agent_id": claude.id},
            headers=owner,
        )
    ).json()
    role_agent_id = pm["project_agent_id"]
    assert role_agent_id

    refused = await multi_user_client.delete(f"{path}/identities/{pm['id']}", headers=member)
    assert refused.status_code == 403, refused.text
    for headers, project_id in ((member, created["id"]), (owner, other["id"])):
        started = await multi_user_client.post(
            "/v1/sessions",
            json={"agent_id": role_agent_id, "project_id": project_id},
            headers=headers,
        )
        assert started.status_code == 403, (project_id, started.text)
        assert "project role" in started.text
    for agent_headers in (
        {ORCHESTRATION_SOURCE_HEADER: pm["active_session_id"]},
        {RUNNER_TUNNEL_TOKEN_HEADER: "runner-token"},
    ):
        agent_edit = await multi_user_client.patch(
            f"/v1/agents/{role_agent_id}",
            json={"description": "x"},
            headers={**owner, **agent_headers},
        )
        assert agent_edit.status_code == 403, (agent_headers, agent_edit.text)
        assert "project role" in agent_edit.text
    owner_edit = await multi_user_client.patch(
        f"/v1/agents/{role_agent_id}", json={"description": "Owner note."}, headers=owner
    )
    assert owner_edit.status_code == 200, owner_edit.text

    deleted = await multi_user_client.delete(f"{path}/identities/{pm['id']}", headers=owner)
    assert deleted.status_code == 200, deleted.text


async def test_project_members_list_and_read_role_agents_but_outsiders_cannot(
    multi_user_client: httpx.AsyncClient, project_agents: SqlAlchemyAgentStore
) -> None:
    """scope=project lists a project's role agents for its people; nobody else sees them."""
    owner, member, outsider = _as_user(ALICE), _as_user(BOB), _as_user("eve@example.com")
    created = (
        await multi_user_client.post("/v1/projects", json={"name": "Roles"}, headers=owner)
    ).json()
    path = f"/v1/projects/{created['id']}"
    await multi_user_client.post(f"{path}/shares", json={"user_id": BOB}, headers=owner)
    claude = project_agents.get_by_name("claude-native-ui")
    assert claude is not None
    pm = (
        await multi_user_client.post(
            f"{path}/identities",
            json={"name": "PM", "instructions": "Plan.", "agent_id": claude.id},
            headers=owner,
        )
    ).json()
    role_agent_id = pm["project_agent_id"]

    for headers in (owner, member):
        listed = await multi_user_client.get(
            "/v1/agents", params={"scope": "project", "project_id": created["id"]}, headers=headers
        )
        assert listed.status_code == 200, listed.text
        assert [(a["id"], a["project_id"]) for a in listed.json()["data"]] == [
            (role_agent_id, created["id"])
        ]
    read = (await multi_user_client.get(f"/v1/agents/{role_agent_id}", headers=member)).json()
    assert (read["project_id"], read["user_owned"]) == (created["id"], False)
    owned = (await multi_user_client.get(f"/v1/agents/{role_agent_id}", headers=owner)).json()
    assert owned["user_owned"] is True
    hidden = await multi_user_client.get(
        "/v1/agents", params={"scope": "project", "project_id": created["id"]}, headers=outsider
    )
    assert hidden.status_code == 404
    assert (
        await multi_user_client.get(f"/v1/agents/{role_agent_id}", headers=outsider)
    ).status_code == 404
    mine = (
        await multi_user_client.get("/v1/agents", params={"scope": "user"}, headers=owner)
    ).json()
    assert role_agent_id not in {a["id"] for a in mine["data"]}
