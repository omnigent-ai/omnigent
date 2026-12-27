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
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runtime import user_session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

ALICE = "alice@example.com"
BOB = "bob@example.com"


def _as_user(user: str) -> dict[str, str]:
    """Header identifying the requesting user under header auth."""
    return {"X-Forwarded-Email": user}


@pytest.fixture()
def project_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """Build a FastAPI app that includes the project store."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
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


async def test_factory_project_create_requires_complete_runtime_defaults(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
) -> None:
    """Factory creation validates path shape and the wired host store before persisting."""
    refused = await project_client.post(
        "/v1/projects",
        json={
            "name": "Incomplete Factory",
            "config": {"host_id": "host_abc"},
            "factory_enabled": True,
        },
    )
    assert refused.status_code == 400, refused.text
    assert "working directory" in refused.json()["error"]["message"]
    assert (await project_client.get("/v1/projects")).json()["data"] == []

    relative = await project_client.post(
        "/v1/projects",
        json={
            "name": "Relative Factory",
            "config": {"host_id": "a" * 32, "workspace": "work/project"},
            "factory_enabled": True,
        },
    )
    assert relative.status_code == 400, relative.text
    assert "absolute" in relative.json()["error"]["message"]

    unknown_host = await project_client.post(
        "/v1/projects",
        json={
            "name": "Unknown-host Factory",
            "config": {"host_id": "b" * 32, "workspace": "/work/project"},
            "factory_enabled": True,
        },
    )
    assert unknown_host.status_code == 404, unknown_host.text
    assert unknown_host.json()["detail"] == "host not found"
    assert (await project_client.get("/v1/projects")).json()["data"] == []

    project_app.state.host_store.upsert_on_connect("a" * 32, "factory-host", RESERVED_USER_LOCAL)
    connected = await project_client.post(
        "/v1/projects",
        json={
            "name": "Connected Factory",
            "config": {"host_id": "a" * 32, "workspace": "/work/project"},
            "factory_enabled": True,
        },
    )
    assert connected.status_code == 200, connected.text

    managed = await project_client.post(
        "/v1/projects",
        json={
            "name": "Managed Factory",
            "config": {"host_type": "managed"},
            "factory_enabled": True,
        },
    )
    assert managed.status_code == 200, managed.text


async def test_enabled_factory_project_update_requires_complete_runtime_defaults(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
) -> None:
    """An enabled legacy project cannot save an incomplete connected-host runtime."""
    project_app.state.factory_enabled_for = lambda _user_id: True
    created = await project_client.post(
        "/v1/projects",
        json={
            "name": "Enabled Factory",
            "config": {"host_id": "host_abc"},
        },
    )
    assert created.status_code == 200, created.text
    SqlAlchemyFactorySettingsStore(db_uri).update(
        created.json()["id"], actor_user_id=None, changes={"enabled": True}
    )

    unrelated = await project_client.patch(
        f"/v1/projects/{created.json()['id']}",
        json={"config": {"host_id": "host_abc", "icon": "folder"}},
    )
    assert unrelated.status_code == 200, unrelated.text
    assert unrelated.json()["config"]["icon"] == "folder"

    refused = await project_client.patch(
        f"/v1/projects/{created.json()['id']}",
        json={"config": {"host_id": "host_other", "icon": "folder"}},
    )
    assert refused.status_code == 400, refused.text
    assert "working directory" in refused.json()["error"]["message"]

    managed = await project_client.patch(
        f"/v1/projects/{created.json()['id']}",
        json={"config": {"host_type": "managed", "icon": "folder"}},
    )
    assert managed.status_code == 200, managed.text


@pytest.mark.parametrize("factory_gate_present", [True, False], ids=["off", "missing"])
async def test_rollout_off_factory_project_update_can_repair_runtime(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    factory_gate_present: bool,
) -> None:
    """A saved opt-in skips Factory validation when its rollout is unavailable."""
    created = await project_client.post(
        "/v1/projects",
        json={"name": "Disabled Factory", "config": {"host_id": "host_abc"}},
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=None, changes={"enabled": True}
    )
    if factory_gate_present:
        project_app.state.factory_enabled_for = lambda _user_id: False
    else:
        del project_app.state.factory_enabled_for

    def unexpected_get(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Factory-off config updates must not pre-read the project")

    monkeypatch.setattr(SqlAlchemyProjectStore, "get", unexpected_get)

    repaired = await project_client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"host_id": "host_other"}},
    )

    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["config"]["host_id"] == "host_other"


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
    cfg = {"host_id": "host_abc", "workspace": "/work/repo", "model": "claude-opus-4-8"}
    created = (
        await project_client.post("/v1/projects", json={"name": "Configured", "config": cfg})
    ).json()
    assert created["config"] == cfg
    fetched = (await project_client.get(f"/v1/projects/{created['id']}")).json()
    assert fetched["config"] == cfg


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
        await project_client.post("/v1/projects", json={"name": "P", "config": {"host_id": "old"}})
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
            "/v1/projects", json={"name": "P", "config": {"host_id": "keep"}}
        )
    ).json()
    renamed = await project_client.patch(f"/v1/projects/{created['id']}", json={"name": "P2"})
    assert renamed.json()["config"] == {"host_id": "keep"}


async def test_patch_empty_config_clears_it(project_client: httpx.AsyncClient) -> None:
    """PATCH with config={} clears the stored defaults (distinct from omitting)."""
    created = (
        await project_client.post(
            "/v1/projects", json={"name": "P", "config": {"host_id": "drop"}}
        )
    ).json()
    resp = await project_client.patch(f"/v1/projects/{created['id']}", json={"config": {}})
    assert resp.json()["config"] == {}


@pytest.mark.parametrize(
    ("strict_cleanup", "gate_on"),
    [(False, False), (True, False), (True, True)],
    ids=["ordinary", "cached_cleanup", "strict_gate_on"],
)
async def test_delete_project(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    strict_cleanup: bool,
    gate_on: bool,
) -> None:
    """Ordinary DELETE leaves members untouched, even when a family spans projects."""
    created = (await project_client.post("/v1/projects", json={"name": "Disposable"})).json()
    sessions = SqlAlchemyConversationStore(db_uri)
    member = sessions.create_conversation(
        project_id=created["id"], labels={"omni_project": "Disposable"}
    )
    other = (await project_client.post("/v1/projects", json={"name": "Other"})).json()
    peer = sessions.create_conversation(project_id=other["id"])
    sessions.add_new_sibling(member.id, peer.id, user_id=None, move_existing=True)
    sessions.set_labels(member.id, {"omni_project": "Disposable"})
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == peer.id)
            .values(project_id=other["id"])
        )
    before = {sid: sessions.get_conversation(sid) for sid in (member.id, peer.id)}
    if strict_cleanup:
        project_app.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
        SqlAlchemyFactorySettingsStore(db_uri).update(
            created["id"], actor_user_id=None, changes={"enabled": True}
        )
        advertised = await project_client.get("/v1/sessions/projects")
        assert (
            next(row for row in advertised.json() if row["id"] == created["id"])[
                "project_sessions_cleanup"
            ]
            is True
        )
        if not gate_on:
            project_app.state.feature_flags = FeatureFlags()
        refused = await project_client.delete(
            f"/v1/projects/{created['id']}", params={"require_session_cleanup": "true"}
        )
        assert refused.status_code == 409, refused.text
        error = refused.json()["error"]
        if gate_on:
            assert error["cleanup_code"] == "members_remaining"
            assert error["remaining_members"] == 1
            assert error["remaining_members_truncated"] is False
            assert error["cleanup_batch_size"] == 100
        else:
            assert error["cleanup_code"] == "factory_off"
            assert "archive and unfile sessions individually" in error["message"]
        assert (await project_client.get(f"/v1/projects/{created['id']}")).status_code == 200
        assert {sid: sessions.get_conversation(sid) for sid in before} == before
        project_app.state.feature_flags = FeatureFlags()
    resp = await project_client.delete(f"/v1/projects/{created['id']}")
    assert resp.status_code == 200 and resp.json()["deleted"] is True
    kept = sessions.get_conversation(member.id)
    assert kept is not None and not kept.archived and kept.project_id == created["id"]
    assert kept.labels["omni_project"] == "Disposable"
    assert {sid: sessions.get_conversation(sid) for sid in before} == before
    assert (await project_client.get(f"/v1/projects/{other['id']}")).status_code == 200
    assert (await project_client.delete(f"/v1/projects/{created['id']}")).status_code == 404


async def test_session_projects_ignores_retired_labels(
    project_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Only project rows appear; a label-only session remains unfiled."""
    conv_store = SqlAlchemyConversationStore(db_uri)

    # An empty first-class project — invisible to the label path, must appear.
    empty = (await project_client.post("/v1/projects", json={"name": "Empty FC"})).json()
    # A stale label sharing a project name does not add another folder.
    both = (await project_client.post("/v1/projects", json={"name": "Both"})).json()
    conv_both = conv_store.create_conversation()
    conv_store.set_labels(conv_both.id, {"omni_project": "Both"})
    # A label without a project row conveys no membership.
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent = agent_store.create("a" * 32, name="project-agent", bundle_location="test:///bundle")
    conv_label = conv_store.create_conversation(agent_id=agent.id)
    conv_store.set_labels(conv_label.id, {"omni_project": "Label Only"})

    resp = await project_client.get("/v1/sessions/projects")
    assert resp.status_code == 200
    assert resp.json() == [
        {"id": both["id"], "name": "Both", "icon": None, "muted": False, "factory_enabled": False},
        {
            "id": empty["id"],
            "name": "Empty FC",
            "icon": None,
            "muted": False,
            "factory_enabled": False,
        },
    ]

    unfiled = await project_client.get("/v1/sessions", params={"project": ""})
    assert unfiled.status_code == 200, unfiled.text
    assert conv_label.id in {row["id"] for row in unfiled.json()["data"]}
    members = await project_client.get("/v1/sessions", params={"project": "Label Only"})
    assert members.status_code == 200, members.text
    assert members.json()["data"] == []


@pytest.mark.parametrize("factory_config_on", [False, True], ids=["plain", "factory"])
async def test_session_projects_surfaces_config_icon(
    project_client: httpx.AsyncClient,
    project_app: FastAPI,
    db_uri: str,
    factory_config_on: bool,
) -> None:
    """A first-class project's ``config.icon`` surfaces in the sidebar listing
    so the folder can render the emoji; a non-string/absent icon stays None."""
    fire = (
        await project_client.post("/v1/projects", json={"name": "Fire", "config": {"icon": "🔥"}})
    ).json()
    # A config without an icon key surfaces None (default folder glyph).
    plain = (
        await project_client.post(
            "/v1/projects", json={"name": "Plain", "config": {"host_id": "h"}}
        )
    ).json()

    if factory_config_on:
        settings = SqlAlchemyFactorySettingsStore(db_uri)
        for project in (fire, plain):
            settings.update(project["id"], actor_user_id=None, changes={"enabled": True})

    resolutions: list[tuple[str, str | None]] = []
    deployment_enabled = owner_enabled = False

    class RecordingFlags(FeatureFlags):
        def may_be_enabled(self, feature: Feature) -> bool:
            if feature is Feature.FACTORY:
                resolutions.append(("deployment", None))
                return deployment_enabled
            return super().may_be_enabled(feature)

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            if feature is Feature.FACTORY:
                resolutions.append(("owner", user_id))
                return owner_enabled
            return super().enabled_for(feature, user_id)

    project_app.state.feature_flags = RecordingFlags()
    for deployment_enabled, owner_enabled in ((False, False), (True, False), (True, True)):
        resolutions.clear()
        resp = await project_client.get("/v1/sessions/projects")
        assert resp.status_code == 200
        assert resolutions == (
            [("deployment", None), *([("owner", None)] if deployment_enabled else [])]
            if factory_config_on
            else []
        )
        cleanup = (
            {"project_sessions_cleanup": True}
            if factory_config_on and deployment_enabled and owner_enabled
            else {}
        )
        assert resp.json() == [
            {
                "id": fire["id"],
                "name": "Fire",
                "icon": "🔥",
                "muted": False,
                "factory_enabled": factory_config_on,
                **cleanup,
            },
            {
                "id": plain["id"],
                "name": "Plain",
                "icon": None,
                "muted": False,
                "factory_enabled": factory_config_on,
                **cleanup,
            },
        ]


async def test_session_projects_surfaces_config_muted(
    project_client: httpx.AsyncClient,
) -> None:
    """Only a literal ``config.muted: true`` marks the sidebar folder muted."""
    muted = (
        await project_client.post("/v1/projects", json={"name": "A", "config": {"muted": True}})
    ).json()
    # A non-boolean value someone else wrote into the opaque config doesn't mute.
    truthy = (
        await project_client.post("/v1/projects", json={"name": "B", "config": {"muted": "yes"}})
    ).json()

    resp = await project_client.get("/v1/sessions/projects")
    assert resp.status_code == 200
    assert resp.json() == [
        {"id": muted["id"], "name": "A", "icon": None, "muted": True, "factory_enabled": False},
        {"id": truthy["id"], "name": "B", "icon": None, "muted": False, "factory_enabled": False},
    ]


# ── Multi-user: projects are owner-private ─────────────────────────────


@pytest.fixture()
def multi_user_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """A project-enabled app with header auth, so each request has an owner."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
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
        await _wait_for_events(alice_events, 1)

        renamed = await multi_user_client.patch(
            f"/v1/projects/{created.json()['id']}",
            json={"name": "Live folder renamed"},
            headers=_as_user(ALICE),
        )
        assert renamed.status_code == 200
        await _wait_for_events(alice_events, 2)

        deleted = await multi_user_client.delete(
            f"/v1/projects/{created.json()['id']}", headers=_as_user(ALICE)
        )
        assert deleted.status_code == 200
        await _wait_for_events(alice_events, 3)

        assert alice_events == [{"type": "projects_changed"}] * 3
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
