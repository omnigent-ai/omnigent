"""The sharing mode caps whichever project access provider the server registers."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.server import session_sharing
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, SharingMode
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import AS_BOB, _app, _client, _level, _seed
from tests.server.test_project_access_provider import AGENT_ID, ALICE, BOB

CAROL = "carol@example.com"
SHAREABLE = "/home/alice/board"


MODES: dict[str, Callable[[], Any]] = {
    "on": lambda: SharingMode.ON,
    "read_only": lambda: SharingMode.READ_ONLY,
    "restricted_read_only": lambda: SharingMode.RESTRICTED_READ_ONLY,
    "off": lambda: SharingMode.OFF,
}


def _uncapped() -> bool:
    return False


def _project_with_sessions(
    db_uri: str, workspaces: Sequence[str | None]
) -> tuple[Project, list[str]]:
    """Alice's Factory project shared with Bob at EDIT, with one session per workspace."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", ALICE)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, BOB, LEVEL_EDIT, actor=ALICE)
    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [
        conversations.create_conversation(
            agent_id=AGENT_ID, workspace=workspace, project_id=project_id
        ).id
        for workspace in workspaces
    ]
    return project, sessions


def _policy(
    db_uri: str, inner: Any, mode: Callable[[], Any], *, cap: Callable[[], Any] | None = None
) -> SharingPolicyProvider:
    state = SimpleNamespace(sharing_mode=lambda: SharingMode.ON, factory_sharing_mode=mode)
    return SharingPolicyProvider(
        inner,
        state=state,
        conversations=SqlAlchemyConversationStore(db_uri),
        cap_project_levels=cap,
    )


def _granted(policy: SharingPolicyProvider, project: Project, level: int) -> bool:
    try:
        policy.grant(project, CAROL, level, actor=ALICE)
    except OmnigentError:
        return False
    return True


def test_a_deployment_s_wider_read_only_set_is_the_cap(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment s wider read only set is the cap."""
    monkeypatch.setattr(
        session_sharing, "READ_ONLY_MODE_LEVELS", frozenset({LEVEL_READ, LEVEL_EDIT})
    )
    project, _ = _project_with_sessions(db_uri, [SHAREABLE])
    shares = SqlProjectShareProvider(db_uri)
    shares.grant(project, BOB, LEVEL_MANAGE, actor=ALICE)
    policy = _policy(db_uri, shares, MODES["read_only"])

    assert policy.level(project, BOB) == LEVEL_EDIT
    assert policy.levels([project.id], BOB) == {project.id: LEVEL_EDIT}
    assert _granted(policy, project, LEVEL_EDIT) and not _granted(policy, project, LEVEL_MANAGE)


@pytest.mark.asyncio
async def test_core_access_reads_the_mode_on_every_request(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)

        async def project_level() -> int | None:
            response = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
            return response.json()["permission_level"] if response.status_code == 200 else None

        observed = []
        for mode in ("on", "read_only", "off", "on"):
            app.state.factory_sharing_mode = MODES[mode]
            observed.append((await _level(client, session_id), await project_level()))
    assert observed == [
        (LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_READ, LEVEL_READ),
        (None, None),
        (LEVEL_EDIT, LEVEL_EDIT),
    ]


@pytest.mark.asyncio
async def test_a_deployment_can_lift_the_cap_after_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    app.state.factory_sharing_mode = MODES["read_only"]
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None

        async def project_levels() -> tuple[int | None, list[int]]:
            got = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
            listed = await client.get("/v1/projects", headers=AS_BOB)
            assert got.status_code == 200 and listed.status_code == 200, (got.text, listed.text)
            return got.json()["permission_level"], [
                row["permission_level"]
                for row in listed.json()["shared_projects"]
                if row["id"] == project_id
            ]

        observed = []
        for setting in ("unset", False, "false", True, False, "unset"):
            if setting == "unset":
                if hasattr(app.state, "factory_cap_project_levels"):
                    del app.state.factory_cap_project_levels
            else:
                app.state.factory_cap_project_levels = setting
            observed.append(
                (
                    await _level(client, session_id),
                    await project_levels(),
                    _granted(app.state.project_access_provider, project, LEVEL_MANAGE),
                )
            )
    capped = (LEVEL_READ, (LEVEL_READ, [LEVEL_READ]), False)
    uncapped = (LEVEL_READ, (LEVEL_MANAGE, [LEVEL_MANAGE]), True)
    assert observed == [capped, uncapped, capped, capped, uncapped, capped]


def test_restricted_mode_gives_nothing_on_home_root_or_unknown_directories(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = [SHAREABLE, "/home/alice", "/", None]
    project, sessions = _project_with_sessions(db_uri, workspaces)
    shares = SqlProjectShareProvider(db_uri)

    restricted = _policy(db_uri, shares, MODES["restricted_read_only"])
    read_only = _policy(db_uri, shares, MODES["read_only"])

    conversations = restricted._conversations
    assert conversations is not None
    hydrate = conversations.get_conversations
    label_keys_seen: list[tuple[str, ...] | None] = []

    def load(ids: list[str], *, label_keys: tuple[str, ...] | None = None) -> Any:
        label_keys_seen.append(label_keys)
        return hydrate(ids, label_keys=label_keys)

    monkeypatch.setattr(conversations, "get_conversations", load)
    assert restricted.session_levels(BOB, sessions) == {sessions[0]: LEVEL_READ}
    assert label_keys_seen == [()]
    assert read_only.session_levels(BOB, sessions) == dict.fromkeys(sessions, LEVEL_READ)
    # Grants carry no directory, so the rule doesn't block sharing the project.
    assert _granted(restricted, project, LEVEL_READ)
