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
from omnigent.factory.sharing_policy import SharingPolicyProvider, factory_sharing_mode
from omnigent.server import session_sharing
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, SharingMode
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    DefaultProjectAccessProvider,
    Page,
)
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


def _uncapped() -> bool:
    return False


def _raise_setting() -> bool:
    raise RuntimeError("setting unavailable")


#: Readers of the project-level cap that keep it, as today.
KEEPS_CAP: dict[str, Callable[[], Any] | None] = {
    "unset": None,
    "true": lambda: True,
    "none": lambda: None,
    "zero": lambda: 0,
    "string": lambda: "false",
    "raises": _raise_setting,
}
ALL_GRANTS = frozenset(GRANTABLE_LEVELS)
# What an older server stored for a commenter; no longer a project level.
LEGACY_COMMENT_LEVEL = 5


class _InjectedProvider(DefaultProjectAccessProvider):
    """An injected provider: the owner holds MANAGE, Bob EDIT, and both get EDIT on
    project sessions, the most a project confers."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.granted: list[int] = []

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else LEVEL_EDIT

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEVEL_EDIT)

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        return Page(items=[self.project.id])

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        self.granted.append(level)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEVEL_EDIT)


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


def _observed(db_uri: str, kind: str, mode: str, cap: Callable[[], Any] | None) -> tuple[Any, ...]:
    """Bob's answers on Alice's project shared with him at EDIT, and the levels Carol may
    be granted; the owner's level and the stored grants are checked on the way."""
    project, (session_id,) = _project_with_sessions(db_uri, [SHAREABLE])
    inner = SqlProjectShareProvider(db_uri) if kind == "default" else _InjectedProvider(project)
    policy = _policy(db_uri, inner, MODES[mode], cap=cap)

    observed = (
        policy.level(project, BOB),
        policy.levels([project.id], BOB).get(project.id),
        policy.session_levels(BOB, [session_id]).get(session_id),
        project.id in policy.shared_with_me(BOB, after=None, limit=10).items,
        frozenset(level for level in GRANTABLE_LEVELS if _granted(policy, project, level)),
    )

    # The owner's MANAGE is never capped, in any mode.
    assert policy.level(project, ALICE) == LEVEL_MANAGE
    # Stored grants survive any mode, and listing them always works.
    assert BOB in [
        grant.user_id
        for grant in SqlProjectShareProvider(db_uri).grants(project, after=None, limit=10).items
    ]
    return observed


@pytest.mark.parametrize("cap", list(KEEPS_CAP.values()), ids=list(KEEPS_CAP))
@pytest.mark.parametrize("kind", ["default", "injected"])
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("on", (LEVEL_EDIT, LEVEL_EDIT, LEVEL_EDIT, True, ALL_GRANTS)),
        ("read_only", (LEVEL_READ, LEVEL_READ, LEVEL_READ, True, {LEVEL_READ})),
        ("restricted_read_only", (LEVEL_READ, LEVEL_READ, LEVEL_READ, True, {LEVEL_READ})),
        ("off", (None, None, None, False, frozenset())),
        ("raising", (None, None, None, False, frozenset())),
    ],
)
def test_each_mode_caps_every_provider_answer_but_never_the_owner(
    db_uri: str, kind: str, mode: str, expected: tuple[Any, ...], cap: Callable[[], Any] | None
) -> None:
    assert _observed(db_uri, kind, mode, cap) == expected


@pytest.mark.parametrize("kind", ["default", "injected"])
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("on", (LEVEL_EDIT, LEVEL_EDIT, LEVEL_EDIT, True, ALL_GRANTS)),
        ("read_only", (LEVEL_EDIT, LEVEL_EDIT, LEVEL_READ, True, ALL_GRANTS)),
        ("restricted_read_only", (LEVEL_EDIT, LEVEL_EDIT, LEVEL_READ, True, ALL_GRANTS)),
        ("off", (None, None, None, False, frozenset())),
        ("raising", (None, None, None, False, frozenset())),
    ],
)
def test_lifting_the_cap_frees_project_levels_and_grants_but_not_sessions_or_off(
    db_uri: str, kind: str, mode: str, expected: tuple[Any, ...]
) -> None:
    assert _observed(db_uri, kind, mode, _uncapped) == expected


@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
def test_lifting_the_cap_passes_every_project_level_as_granted(db_uri: str, mode: str) -> None:
    project, _ = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, SqlProjectShareProvider(db_uri), MODES[mode], cap=_uncapped)
    grantees = {level: f"grantee-{level}@example.com" for level in GRANTABLE_LEVELS}
    for level, user_id in grantees.items():
        policy.grant(project, user_id, level, actor=ALICE)

    assert {
        level: (policy.level(project, user_id), policy.levels([project.id], user_id))
        for level, user_id in grantees.items()
    } == {level: (level, {project.id: level}) for level in GRANTABLE_LEVELS}
    capped = _policy(db_uri, policy.inner, MODES[mode])
    assert {level: capped.level(project, user_id) for level, user_id in grantees.items()} == (
        dict.fromkeys(GRANTABLE_LEVELS, LEVEL_READ)
    )


@pytest.mark.parametrize("kind", ["default", "injected"])
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
def test_lifting_the_cap_leaves_project_session_access_as_it_was(
    db_uri: str, kind: str, mode: str
) -> None:
    workspaces = [SHAREABLE, "/home/alice", "/", None]
    project, sessions = _project_with_sessions(db_uri, workspaces)
    # Only the injected provider answers for a session the store doesn't have.
    asked = [*sessions, uuid.uuid4().hex]
    inner = SqlProjectShareProvider(db_uri) if kind == "default" else _InjectedProvider(project)
    uncapped = _policy(db_uri, inner, MODES[mode], cap=_uncapped)

    if mode == "restricted_read_only":
        expected = {sessions[0]: LEVEL_READ}
    else:
        expected = dict.fromkeys(asked if kind == "injected" else sessions, LEVEL_READ)
    for user_id in (BOB, ALICE):
        assert uncapped.session_levels(user_id, asked) == expected
        assert _policy(db_uri, inner, MODES[mode]).session_levels(user_id, asked) == expected


def test_the_setting_is_read_on_every_call(db_uri: str) -> None:
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    setting: dict[str, Any] = {}
    policy = _policy(
        db_uri,
        SqlProjectShareProvider(db_uri),
        MODES["read_only"],
        cap=lambda: setting.get("cap", True),
    )

    observed = []
    for cap in (True, False, "false", False, True):
        setting["cap"] = cap
        observed.append(
            (
                policy.level(project, BOB),
                _granted(policy, project, LEVEL_MANAGE),
                policy.session_levels(BOB, sessions),
            )
        )
    capped = (LEVEL_READ, False, {sessions[0]: LEVEL_READ})
    uncapped = (LEVEL_EDIT, True, {sessions[0]: LEVEL_READ})
    assert observed == [capped, uncapped, capped, uncapped, capped]


def test_the_owner_s_access_to_member_sessions_is_capped_like_anyone_s(db_uri: str) -> None:
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    inner = _InjectedProvider(project)

    assert _policy(db_uri, inner, MODES["on"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_EDIT
    }
    assert _policy(db_uri, inner, MODES["read_only"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_READ
    }
    assert _policy(db_uri, inner, MODES["off"]).session_levels(ALICE, sessions) == {}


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


def test_a_deployment_s_wider_read_only_set_is_the_cap(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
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


class _UnknownLevelProvider(_InjectedProvider):
    """An injected provider answering Bob with a level that isn't READ, EDIT or MANAGE."""

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else LEGACY_COMMENT_LEVEL

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEGACY_COMMENT_LEVEL)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEGACY_COMMENT_LEVEL)


@pytest.mark.parametrize("cap", [None, _uncapped], ids=["capped", "uncapped"])
@pytest.mark.parametrize("mode", ["on", "read_only", "restricted_read_only"])
def test_an_unknown_project_level_gives_nothing_in_any_mode(
    db_uri: str, mode: str, cap: Callable[[], Any] | None
) -> None:
    """Levels compare as ints, so a level outside READ, EDIT and MANAGE never passes as one."""
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, _UnknownLevelProvider(project), MODES[mode], cap=cap)

    assert policy.level(project, BOB) is None
    assert policy.levels([project.id], BOB) == {}
    assert policy.level(project, ALICE) == LEVEL_MANAGE
    if mode != "on":
        # Read-only modes give READ only for a level that reaches it.
        assert policy.session_levels(BOB, sessions) == {}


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
