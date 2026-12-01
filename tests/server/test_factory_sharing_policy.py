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
from omnigent.factory import sharing_policy
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider, factory_sharing_mode
from omnigent.server import session_sharing
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    SharingMode,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import OwnerOnlyProjectAccessProvider, Page
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import AS_BOB, _app, _client, _level, _seed
from tests.server.test_project_access_provider import AGENT_ID, ALICE, BOB

CAROL = "carol@example.com"
SHAREABLE = "/home/alice/board"


def _raise() -> SharingMode:
    raise RuntimeError("mode unavailable")


MODES: dict[str, Callable[[], Any]] = {
    "on": lambda: SharingMode.ON,
    "read_only": lambda: SharingMode.READ_ONLY,
    "restricted_read_only": lambda: SharingMode.RESTRICTED_READ_ONLY,
    "off": lambda: SharingMode.OFF,
    "raising": _raise,
}


class _InjectedProvider(OwnerOnlyProjectAccessProvider):
    """An injected provider granting Bob EDIT and the owner MANAGE on project sessions."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.granted: list[int] = []

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_OWNER if project.user_id == user_id else LEVEL_EDIT

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEVEL_EDIT)

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        return Page(items=[self.project.id])

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        self.granted.append(level)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEVEL_MANAGE if user_id == ALICE else LEVEL_EDIT)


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


def _policy(db_uri: str, inner: Any, mode: Callable[[], Any]) -> SharingPolicyProvider:
    state = SimpleNamespace(sharing_mode=lambda: SharingMode.ON, factory_sharing_mode=mode)
    return SharingPolicyProvider(
        inner, state=state, conversations=SqlAlchemyConversationStore(db_uri)
    )


def _granted(policy: SharingPolicyProvider, project: Project, level: int) -> bool:
    try:
        policy.grant(project, CAROL, level, actor=ALICE)
    except OmnigentError:
        return False
    return True


@pytest.mark.parametrize("kind", ["default", "injected"])
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("on", (LEVEL_EDIT, LEVEL_EDIT, LEVEL_EDIT, True, (True, True))),
        ("read_only", (LEVEL_READ, LEVEL_READ, LEVEL_READ, True, (False, True))),
        ("restricted_read_only", (LEVEL_READ, LEVEL_READ, LEVEL_READ, True, (False, True))),
        ("off", (None, None, None, False, (False, False))),
        ("raising", (None, None, None, False, (False, False))),
    ],
)
def test_each_mode_caps_every_provider_answer_but_never_the_owner(
    db_uri: str, kind: str, mode: str, expected: tuple[Any, ...]
) -> None:
    project, (session_id,) = _project_with_sessions(db_uri, [SHAREABLE])
    inner = SqlProjectShareProvider(db_uri) if kind == "default" else _InjectedProvider(project)
    policy = _policy(db_uri, inner, MODES[mode])

    observed = (
        policy.level(project, BOB),
        policy.levels([project.id], BOB).get(project.id),
        policy.session_levels(BOB, [session_id]).get(session_id),
        project.id in policy.shared_with_me(BOB, after=None, limit=10).items,
        (_granted(policy, project, LEVEL_EDIT), _granted(policy, project, LEVEL_READ)),
    )

    assert observed == expected
    assert policy.level(project, ALICE) == LEVEL_OWNER
    # Stored grants survive any mode, and listing them always works.
    assert BOB in [
        grant.user_id
        for grant in SqlProjectShareProvider(db_uri).grants(project, after=None, limit=10).items
    ]


def test_the_owner_s_access_to_member_sessions_is_capped_like_anyone_s(db_uri: str) -> None:
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    inner = _InjectedProvider(project)

    assert _policy(db_uri, inner, MODES["on"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_MANAGE
    }
    assert _policy(db_uri, inner, MODES["read_only"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_READ
    }
    assert _policy(db_uri, inner, MODES["off"]).session_levels(ALICE, sessions) == {}


def test_restricted_mode_gives_nothing_on_home_root_or_unknown_directories(db_uri: str) -> None:
    workspaces = [SHAREABLE, "/home/alice", "/", None]
    project, sessions = _project_with_sessions(db_uri, workspaces)
    shares = SqlProjectShareProvider(db_uri)

    restricted = _policy(db_uri, shares, MODES["restricted_read_only"])
    read_only = _policy(db_uri, shares, MODES["read_only"])

    assert restricted.session_levels(BOB, sessions) == {sessions[0]: LEVEL_READ}
    assert read_only.session_levels(BOB, sessions) == dict.fromkeys(sessions, LEVEL_READ)
    # Grants carry no directory, so the rule doesn't block sharing the project.
    assert _granted(restricted, project, LEVEL_READ)


def test_session_only_capping_lets_project_levels_through(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharing_policy, "CAP_PROJECT_LEVELS", False)
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, SqlProjectShareProvider(db_uri), MODES["read_only"])

    assert policy.level(project, BOB) == LEVEL_EDIT
    assert policy.session_levels(BOB, sessions) == {sessions[0]: LEVEL_READ}
    assert _granted(policy, project, LEVEL_EDIT)
    assert not _granted(_policy(db_uri, policy.inner, MODES["off"]), project, LEVEL_READ)


def test_a_deployment_s_wider_read_only_set_is_the_cap(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        session_sharing, "READ_ONLY_MODE_LEVELS", frozenset({LEVEL_READ, LEVEL_COMMENT})
    )
    project, _ = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, _InjectedProvider(project), MODES["read_only"])

    assert policy.level(project, BOB) == LEVEL_COMMENT
    assert _granted(policy, project, LEVEL_COMMENT) and not _granted(policy, project, LEVEL_EDIT)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"sharing_mode": lambda: SharingMode.READ_ONLY}, SharingMode.READ_ONLY),
        (
            {"sharing_mode": lambda: SharingMode.ON, "factory_sharing_mode": lambda: "off"},
            SharingMode.OFF,
        ),
        ({"sharing_mode": lambda: SharingMode.ON, "factory_sharing_mode": None}, SharingMode.ON),
        ({"factory_sharing_mode": lambda: "everything"}, SharingMode.OFF),
        ({"factory_sharing_mode": _raise}, SharingMode.OFF),
        ({"factory_sharing_mode": SharingMode.ON}, SharingMode.OFF),
        ({}, SharingMode.OFF),
    ],
    ids=[
        "session-mode",
        "factory-mode-wins",
        "unset",
        "unknown",
        "raises",
        "not-callable",
        "none",
    ],
)
def test_the_mode_prefers_factory_s_reader_and_fails_closed(
    state: dict[str, Any], expected: SharingMode
) -> None:
    assert factory_sharing_mode(SimpleNamespace(**state)) == expected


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
