"""A project's Factory settings in ``projects.config.factory``, and the owner's opt-in."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import (
    SqlAlchemyFactorySettingsStore,
    factory_settings,
    factory_turned_on,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"


@pytest.fixture
def projects(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
def settings(db_uri: str) -> SqlAlchemyFactorySettingsStore:
    return SqlAlchemyFactorySettingsStore(db_uri)


def test_the_owner_turns_factory_on_and_that_creates_the_lead(
    db_uri: str, projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    # Every setting is owner-only unless listed, including ones this version doesn't know.
    for changes in (
        {"enabled": True},
        {"board_readers": [uuid.uuid4().hex]},
        {"readers_v2": [uuid.uuid4().hex]},
        {"mandate": "x"},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=MANAGER, changes=changes)
        assert refused.value.code == ErrorCode.FORBIDDEN
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    with pytest.raises(OmnigentError) as invalid:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": "yes"})
    assert invalid.value.code == ErrorCode.INVALID_INPUT

    project = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert project is not None and factory_turned_on(project.config)
    assert project.config["model"] == "m1"
    lead = identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.is_lead
    # Turning it off keeps the data; turning it on again brings back a removed Lead.
    identities.delete_identity(project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER)
    off = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": False})
    assert off is not None and not factory_turned_on(off.config)
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None
    assert settings.update(uuid.uuid4().hex, actor_user_id=OWNER, changes={}) is None
    assert settings.update("not-an-id", actor_user_id=OWNER, changes={}) is None


def test_writes_change_only_the_keys_they_name(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_settings, "NON_OWNER_SETTINGS", frozenset({"mandate", "stages"}))
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"enabled": True, "from_a_newer_server": {"keep": 1}},
    )
    # A listed key is open to others; one unlisted key refuses the whole write.
    with pytest.raises(OmnigentError) as refused:
        settings.update(project_id, actor_user_id=MANAGER, changes={"mandate": "x", "landing": {}})
    assert refused.value.code == ErrorCode.FORBIDDEN
    edited = settings.update(
        project_id, actor_user_id=MANAGER, changes={"mandate": "Be careful.", "stages": None}
    )
    assert edited is not None and factory_settings(edited.config) == {
        "enabled": True,
        "from_a_newer_server": {"keep": 1},
        "mandate": "Be careful.",
    }
    removed = settings.update(project_id, actor_user_id=MANAGER, changes={"mandate": None})
    assert removed is not None and "mandate" not in factory_settings(removed.config)


def test_generic_config_writes_keep_the_factory_namespace(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    """The project store ignores a client's ``factory`` key and keeps the stored one."""
    project_id = uuid.uuid4().hex
    created = projects.create(
        project_id, "Board", OWNER, config={"model": "m1", "factory": {"enabled": True}}
    )
    assert created.config == {"model": "m1"}
    settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "M"})
    replaced = projects.update(
        project_id,
        user_id=OWNER,
        config={"model": "m2", "factory": {"enabled": False, "mandate": "stale"}},
    )
    assert replaced is not None and replaced.config == {
        "model": "m2",
        "factory": {"enabled": True, "mandate": "M"},
    }
    cleared = projects.update(project_id, user_id=OWNER, config={})
    assert cleared is not None and cleared.config == {"factory": {"enabled": True, "mandate": "M"}}
    # A project that never turned Factory on behaves as before.
    plain = uuid.uuid4().hex
    projects.create(plain, "Plain", OWNER, config={"model": "m1"})
    plain_cleared = projects.update(plain, user_id=OWNER, config={})
    assert plain_cleared is not None and plain_cleared.config == {}


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield
