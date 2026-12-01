"""The pluggable project access provider: levels, the owner-only default, and darkness.

While ``factory`` is off, project and session access stay owner-only and no
route consults the injected provider.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
    OwnerOnlyProjectAccessProvider,
    Page,
    ProjectAccessProvider,
    higher_level,
    level_satisfies,
    session_level_via_project,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

ALICE = "alice@example.com"
BOB = "bob@example.com"
AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
_PROVIDER_METHODS = (
    "level",
    "levels",
    "shared_with_me",
    "grants",
    "grant",
    "revoke",
    "session_levels",
    "on_project_created",
    "on_project_deleted",
)


def _project(owner: str | None) -> Project:
    return Project(id="a" * 32, name="Board", user_id=owner, created_at=0)


def test_levels_keep_their_stored_values() -> None:
    # Share rows store these numbers, so they must never change.
    assert (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_COMMENT) == (1, 2, 3, 4, 5)
    assert GRANTABLE_LEVELS == (LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE)


@pytest.mark.parametrize(
    ("level", "required", "expected"),
    [
        (None, LEVEL_READ, False),
        (LEVEL_READ, LEVEL_READ, True),
        (LEVEL_READ, LEVEL_COMMENT, False),
        (LEVEL_COMMENT, LEVEL_READ, True),
        (LEVEL_COMMENT, LEVEL_EDIT, False),
        (LEVEL_EDIT, LEVEL_COMMENT, True),
        (LEVEL_MANAGE, LEVEL_EDIT, True),
        (LEVEL_MANAGE, LEVEL_OWNER, False),
        (LEVEL_OWNER, LEVEL_MANAGE, True),
        (LEVEL_COMMENT, LEVEL_OWNER, False),
        (LEVEL_COMMENT, LEVEL_MANAGE, False),
    ],
)
def test_levels_compare_by_rank_so_comment_sits_between_read_and_edit(
    level: int | None, required: int, expected: bool
) -> None:
    # COMMENT is stored as 5 but must never satisfy OWNER (4) or MANAGE (3).
    assert level_satisfies(level, required) is expected


def test_unknown_levels_fail_closed() -> None:
    assert level_satisfies(LEVEL_OWNER, 9) is False
    assert level_satisfies(0, LEVEL_READ) is False
    assert level_satisfies(9, LEVEL_READ) is False


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (LEVEL_COMMENT, LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_OWNER, LEVEL_COMMENT, LEVEL_OWNER),
        (LEVEL_COMMENT, LEVEL_READ, LEVEL_COMMENT),
        (None, LEVEL_READ, LEVEL_READ),
        (LEVEL_READ, None, LEVEL_READ),
        (None, None, None),
        (9, None, None),
        (9, LEVEL_READ, LEVEL_READ),
    ],
)
def test_higher_level_combines_by_rank_not_number(
    first: int | None, second: int | None, expected: int | None
) -> None:
    assert higher_level(first, second) == expected


@pytest.mark.parametrize(
    ("project_level", "session_level"),
    [
        (LEVEL_OWNER, LEVEL_MANAGE),
        (LEVEL_MANAGE, LEVEL_EDIT),
        (LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_COMMENT, LEVEL_READ),
        (LEVEL_READ, LEVEL_READ),
        (None, None),
        (9, None),
    ],
)
def test_session_level_via_project_caps_at_edit_and_never_yields_comment(
    project_level: int | None, session_level: int | None
) -> None:
    # Session permissions on main know only READ, EDIT and MANAGE; only the owner gets MANAGE.
    assert session_level_via_project(project_level) == session_level


def test_owner_only_provider_gives_the_owner_alone_a_level() -> None:
    provider = OwnerOnlyProjectAccessProvider()

    assert isinstance(provider, ProjectAccessProvider)
    assert provider.level(_project(ALICE), ALICE) == LEVEL_OWNER
    assert provider.level(_project(ALICE), BOB) is None
    assert provider.level(_project(ALICE), None) is None
    # Single-user mode: the reserved owner scope owns its projects.
    assert provider.level(_project(None), None) == LEVEL_OWNER
    assert provider.levels(["a" * 32], BOB) == {}
    assert provider.session_levels(BOB, ["s" * 32]) == {}
    assert provider.shared_with_me(BOB, after=None, limit=50) == Page(items=[])
    assert provider.grants(_project(ALICE), after=None, limit=50) == Page(items=[])
    provider.revoke(_project(ALICE), BOB, actor=ALICE)
    provider.on_project_created(_project(ALICE))
    provider.on_project_deleted(_project(ALICE))


def test_owner_only_provider_refuses_grants_and_bounds_its_inputs() -> None:
    provider = OwnerOnlyProjectAccessProvider()

    with pytest.raises(OmnigentError, match="doesn't support sharing projects"):
        provider.grant(_project(ALICE), BOB, LEVEL_EDIT, actor=ALICE)
    with pytest.raises(ValueError, match="limit must be positive"):
        provider.shared_with_me(BOB, after=None, limit=0)
    with pytest.raises(ValueError, match="limit must be positive"):
        provider.grants(_project(ALICE), after=None, limit=0)
    with pytest.raises(ValueError, match=f"at most {MAX_LEVELS_BATCH}"):
        provider.levels(["a" * 32] * (MAX_LEVELS_BATCH + 1), BOB)


class _RecordingProvider(OwnerOnlyProjectAccessProvider):
    """Owner-only answers that record every call made to the provider."""

    def __init__(self) -> None:
        self.calls: list[str] = []


def _recording(name: str) -> Callable[..., Any]:
    inner = getattr(OwnerOnlyProjectAccessProvider, name)

    def method(self: _RecordingProvider, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(name)
        return inner(self, *args, **kwargs)

    return method


for _name in _PROVIDER_METHODS:
    setattr(_RecordingProvider, _name, _recording(_name))


def _build_app(
    db_uri: str, tmp_path: Path, provider: ProjectAccessProvider | None, features: str = ""
) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        project_access_provider=provider,
    )


def test_create_app_caps_the_project_shares_provider_or_an_injected_one(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    default = _build_app(db_uri, tmp_path, None).state.project_access_provider
    assert isinstance(default, SharingPolicyProvider)
    assert isinstance(default.inner, SqlProjectShareProvider)
    provider = _RecordingProvider()
    installed = _build_app(db_uri, tmp_path, provider).state.project_access_provider
    assert isinstance(installed, SharingPolicyProvider) and installed.inner is provider


def _seed_session(db_uri: str, owner: str) -> str:
    agents = SqlAlchemyAgentStore(db_uri)
    if agents.get(AGENT_ID) is None:
        agents.create(agent_id=AGENT_ID, name="test-agent", bundle_location=f"{AGENT_ID}/bundle")
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Alice's session", agent_id=AGENT_ID
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    permissions.grant(owner, session.id, LEVEL_OWNER)
    return session.id


async def _exercise_project_and_session_access(app: FastAPI, session_id: str) -> list[Any]:
    """Drive project list/get and session access as the owner and as another user."""
    alice = {"X-Forwarded-Email": ALICE}
    bob = {"X-Forwarded-Email": BOB}
    observed: list[Any] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/projects", json={"name": "Board"}, headers=alice)
        assert created.status_code == 200
        project_id = created.json()["id"]
        filed = await client.patch(
            f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=alice
        )
        observed.append(filed.status_code)
        for headers in (alice, bob):
            listing = await client.get("/v1/projects", headers=headers)
            observed.append((listing.status_code, [p["name"] for p in listing.json()["data"]]))
            fetched = await client.get(f"/v1/projects/{project_id}", headers=headers)
            observed.append(fetched.status_code)
            session = await client.get(f"/v1/sessions/{session_id}", headers=headers)
            observed.append(session.status_code)
            sessions = await client.get(
                "/v1/sessions", params={"project": "Board"}, headers=headers
            )
            observed.append((sessions.status_code, [s["id"] for s in sessions.json()["data"]]))
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "-factory"])
async def test_factory_off_never_consults_the_provider_and_keeps_owner_only_access(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str
) -> None:
    provider = _RecordingProvider()
    app = _build_app(db_uri, tmp_path, provider, features)
    assert app.state.factory_enabled_for(ALICE) is False

    session_id = _seed_session(db_uri, ALICE)

    observed = await _exercise_project_and_session_access(app, session_id)

    assert provider.calls == []
    # Main's owner-only behavior: Alice files, lists and opens; Bob sees nothing.
    assert observed == [
        200,
        (200, ["Board"]),
        200,
        200,
        (200, [session_id]),
        (200, []),
        404,
        404,
        (200, []),
    ]
