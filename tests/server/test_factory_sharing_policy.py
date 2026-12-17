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
from omnigent.stores.project_store.access import DefaultProjectAccessProvider, Page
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

    from tests._helpers.statements import recorded_statements

    with recorded_statements(db_uri) as statements:
        assert policy.member_levels(project, [ALICE, BOB]) == {
            ALICE: LEVEL_MANAGE,
            BOB: LEVEL_EDIT,
        }
    assert sum("FROM project_identities" in sql for sql in statements) == 1
    assert sum("FROM project_shares" in sql for sql in statements) == 1
    assert policy.level(project, BOB) == LEVEL_EDIT
    assert policy.levels([project.id], BOB) == {project.id: LEVEL_EDIT}
    with shares._session_immediate("check_locked_project_access") as session:
        assert policy.level_in_transaction(project, BOB, session=session) == LEVEL_EDIT
        assert policy.member_levels(project, [BOB], session=session) == {BOB: LEVEL_EDIT}
        from omnigent.factory.project_settings import ProjectLeadWitness

        assert SqlAlchemyFactorySettingsStore(db_uri).lead_exists(project.id, session=session)
        witness = ProjectLeadWitness(project, session, session.get_transaction())
        with recorded_statements(db_uri) as statements:
            assert policy.member_levels_with_witness(
                project, [BOB], session=session, lead_witness=witness
            ) == {BOB: LEVEL_EDIT}
        assert not any("FROM project_identities" in sql for sql in statements)
        assert sum("FROM project_shares" in sql for sql in statements) == 1
    # An independent request cannot reuse the previous transaction's witness.
    with shares._session_immediate("check_fresh_project_access") as session:
        with recorded_statements(db_uri) as statements:
            assert policy.member_levels_with_witness(
                project, [BOB], session=session, lead_witness=witness
            ) == {BOB: LEVEL_EDIT}
        assert sum("FROM project_identities" in sql for sql in statements) == 1
        session.commit()
        # Nor can a later transaction on the original Session skip its fresh witness.
        assert SqlAlchemyFactorySettingsStore(db_uri).lead_exists(project.id, session=session)
        current = ProjectLeadWitness(project, session, session.get_transaction())
        session.commit()
        with recorded_statements(db_uri) as statements:
            assert policy.member_levels_with_witness(
                project, [BOB], session=session, lead_witness=current
            ) == {BOB: LEVEL_EDIT}
        assert sum("FROM project_identities" in sql for sql in statements) == 1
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


class _UnknownLevelProvider(_InjectedProvider):
    """An injected provider answering Bob with a level that isn't READ, EDIT or MANAGE."""

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else LEGACY_COMMENT_LEVEL

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEGACY_COMMENT_LEVEL)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEGACY_COMMENT_LEVEL)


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
    assert uncapped.member_levels(project, [ALICE, BOB]) == {ALICE: LEVEL_MANAGE, BOB: LEVEL_EDIT}
    assert _policy(db_uri, inner, MODES[mode]).member_levels(project, [ALICE, BOB]) == {
        ALICE: LEVEL_MANAGE,
        BOB: LEVEL_READ,
    }
    assert _policy(db_uri, inner, MODES["off"]).member_levels(project, [ALICE, BOB]) == {
        ALICE: LEVEL_MANAGE
    }

    if mode == "restricted_read_only":
        expected = {sessions[0]: LEVEL_READ}
    else:
        expected = dict.fromkeys(asked if kind == "injected" else sessions, LEVEL_READ)
    for user_id in (BOB, ALICE):
        assert uncapped.session_levels(user_id, asked) == expected
        assert _policy(db_uri, inner, MODES[mode]).session_levels(user_id, asked) == expected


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


@pytest.mark.parametrize("cap", [None, _uncapped], ids=["capped", "uncapped"])
@pytest.mark.parametrize("mode", ["on", "read_only", "restricted_read_only"])
def test_an_unknown_project_level_gives_nothing_in_any_mode(
    db_uri: str, mode: str, cap: Callable[[], Any] | None
) -> None:
    """Levels compare as ints, so a level outside READ, EDIT and MANAGE never passes as one."""
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, _UnknownLevelProvider(project), MODES[mode], cap=cap)

    assert policy.level(project, BOB) is None
    assert policy.member_levels(project, [ALICE, BOB]) == {ALICE: LEVEL_MANAGE}
    assert policy.levels([project.id], BOB) == {}
    assert policy.level(project, ALICE) == LEVEL_MANAGE
    with SqlProjectShareProvider(db_uri)._session_immediate(
        "check_locked_project_access"
    ) as session:
        assert policy.level_in_transaction(project, BOB, session=session) is None
        assert policy.level_in_transaction(project, ALICE, session=session) == LEVEL_MANAGE
    if mode != "on":
        # Read-only modes give READ only for a level that reaches it.
        assert policy.session_levels(BOB, sessions) == {}
