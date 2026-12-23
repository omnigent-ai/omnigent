"""Guard live sharing caps and the grantable levels reported by the shares route."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.factory.ticket_updates import SocketTickets
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server import session_sharing
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, SharingMode
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.sharing_settings import PublicSharingMaxLevel
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider, Page
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _client, _level, _seed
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
    with shares._session_immediate("check_locked_project_access") as session:
        assert policy.level_in_transaction(project, BOB, session=session) == LEVEL_EDIT
    assert _granted(policy, project, LEVEL_EDIT) and not _granted(policy, project, LEVEL_MANAGE)


@pytest.mark.asyncio
async def test_board_link_access_follows_live_policy_without_granting_project_access(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Link access stays scoped to tickets and revocable as policy changes."""
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    app, _ = _app(db_uri, tmp_path, "factory,factory_board_links")
    async with _client(app) as client:
        session, project = await _seed(db_uri, client, opted_in=True, level=None)
        root = f"/v1/projects/{project}"
        (
            await client.patch(
                root + "/factory/settings",
                json={"mandate": "Private instructions"},
                headers=AS_ALICE,
            )
        ).raise_for_status()
        shares = root + "/factory/shares"
        link = root + "/factory/board-link"
        tickets = root + "/tickets"
        assert (await client.get(tickets)).status_code == 401
        listing = (await client.get(shares, headers=AS_ALICE)).json()
        assert listing["board_link"] == {"level": None, "grantable_levels": ["viewer"]}
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        edit = {"level": "editor"}
        assert (await client.put(link, headers=AS_ALICE, json=edit)).status_code == 403
        app.state.public_sharing_max_level = lambda: PublicSharingMaxLevel.EDIT
        app.state.factory_sharing_allowed = lambda owner: False
        assert (await client.put(link, headers=AS_ALICE, json=edit)).status_code == 403
        app.state.factory_sharing_allowed = None
        assert (
            await client.put(link, headers=AS_ALICE, json={"level": "manager"})
        ).status_code == 422
        agent = {**AS_ALICE, ORCHESTRATION_SOURCE_HEADER: session}
        assert (await client.put(link, headers=agent, json=edit)).status_code == 403
        assert (
            await client.put(link, headers=AS_ALICE, json={"level": "viewer"})
        ).status_code == 200
        assert not app.state.factory.project_has_other_editors(app.state.factory.project(project))
        assert (await client.get(root, headers=AS_BOB)).json()["config"] == {}
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 200
        create = {"title": "Via link"}
        assert (await client.post(tickets, headers=AS_BOB, json=create)).status_code == 403
        assert (await client.put(link, headers=AS_ALICE, json=edit)).status_code == 200
        assert app.state.factory.project_has_other_editors(app.state.factory.project(project))
        ticket = (await client.post(tickets, headers=AS_BOB, json=create)).json()
        detail = f"{tickets}/{ticket['id']}"
        comment = detail + "/comments"
        moved = await client.patch(
            detail, headers=AS_BOB, json={"title": "Updated", "stage_id": "in_progress"}
        )
        assert moved.json()["stage_id"] == "in_progress"
        assert (
            await client.post(comment, headers=AS_BOB, json={"text": "Hello"})
        ).status_code == 200
        settings = (await client.get(root + "/factory", headers=AS_BOB)).json()
        assert settings["permission_level"] == LEVEL_EDIT and settings["board_only"]
        assert settings["mandate"] == "" and "approvals" not in settings["work_rules"]
        for path in (
            shares,
            root + "/files",
            root + "/identities",
            detail + "/sessions",
            detail + "/sign-offs",
        ):
            assert (await client.get(path, headers=AS_BOB)).status_code == 404
        assert (await client.put(link, headers=AS_BOB, json=edit)).status_code == 404
        assert await _level(client, session) is None
        assert (await client.get(shares, headers=AS_ALICE)).json()["data"] == []
        assert (await client.get("/v1/factory/shared-projects", headers=AS_BOB)).json()[
            "data"
        ] == []

        carol = {"X-Forwarded-Email": CAROL}
        named = f"{shares}/{CAROL}"
        # A named Viewer keeps that role even while the board has an Editor link.
        (await client.put(named, headers=AS_ALICE, json={"level": "viewer"})).raise_for_status()
        assert (await client.post(tickets, headers=carol, json=create)).status_code == 403
        (await client.put(named, headers=AS_ALICE, json={"level": "manager"})).raise_for_status()
        assert (await client.put(link, headers=carol, json=edit)).status_code == 200
        app.state.public_sharing_max_level = lambda: PublicSharingMaxLevel.READ
        assert (await client.get(root + "/factory", headers=AS_BOB)).json()[
            "permission_level"
        ] == LEVEL_READ
        app.state.public_sharing_max_level = lambda: PublicSharingMaxLevel.EDIT
        app.state.factory_sharing_mode = MODES["read_only"]
        assert (await client.post(comment, headers=AS_BOB, json={"text": "No"})).status_code == 403
        app.state.factory_sharing_mode = MODES["off"]
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        app.state.factory_sharing_mode = MODES["on"]
        flags = app.state.feature_flags
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        assert (await client.put(link, headers=AS_ALICE, json=edit)).status_code == 404
        assert "board_link" not in (await client.get(shares, headers=AS_ALICE)).json()
        app.state.feature_flags = flags
        assert (await client.get(tickets, headers=AS_BOB)).json()["data"][0]["id"] == ticket["id"]
        with closing(SocketTickets(app.state.factory, BOB)) as watcher:
            watcher.watch({"tickets": [{"project_id": project, "ticket_id": ticket["id"]}]})
            assert [frame["type"] async for frame in watcher.frames()] == ["ticket_activity"]
            app.state.public_sharing = lambda: False
            assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
            assert (
                await client.put(link, headers=AS_ALICE, json={"level": None})
            ).status_code == 200
            assert [frame["type"] async for frame in watcher.frames()] == ["ticket_removed"]
        app.state.public_sharing = lambda: True
        assert (await client.get(tickets, headers=AS_BOB)).status_code == 404
        assert (await client.get(shares, headers=carol)).status_code == 200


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
    """Shares report the same live cap used by grants and project access."""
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
        reported = []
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
            shares = await client.get(
                f"/v1/projects/{project_id}/factory/shares", headers=AS_ALICE
            )
            assert shares.status_code == 200, shares.text
            reported.append(shares.json()["grantable_levels"])
        app.state.factory_sharing_mode = MODES["on"]
        shares = await client.get(f"/v1/projects/{project_id}/factory/shares", headers=AS_ALICE)
        assert shares.status_code == 200, shares.text
        assert shares.json()["grantable_levels"] == ["viewer", "editor", "manager"]
    capped = (LEVEL_READ, (LEVEL_READ, [LEVEL_READ]), False)
    uncapped = (LEVEL_READ, (LEVEL_MANAGE, [LEVEL_MANAGE]), True)
    assert observed == [capped, uncapped, capped, capped, uncapped, capped]
    all_levels = ["viewer", "editor", "manager"]
    assert reported == [["viewer"], all_levels, ["viewer"], ["viewer"], all_levels, ["viewer"]]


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
    capped = _policy(db_uri, inner, MODES[mode])
    for policy, level in ((capped, LEVEL_READ), (uncapped, LEVEL_EDIT)):
        assert policy.level_for_active_project(project, BOB) == policy.level(project, BOB) == level

    if mode == "restricted_read_only":
        expected = {sessions[0]: LEVEL_READ}
    else:
        expected = dict.fromkeys(asked if kind == "injected" else sessions, LEVEL_READ)
    for user_id in (BOB, ALICE):
        assert uncapped.session_levels(user_id, asked) == expected
        assert capped.session_levels(user_id, asked) == expected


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
    assert policy.level_for_active_project(project, BOB) is None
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
