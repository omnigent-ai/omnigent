"""A project's Factory settings in ``projects.config.factory``, and the owner's opt-in."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import SqlProject, workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import (
    SqlAlchemyFactorySettingsStore,
    factory_settings,
    factory_turned_on,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore, encode_config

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

    project = settings.update(
        project_id,
        actor_user_id=OWNER,
        changes={"enabled": True, "future_setting": {"keep": 1}},
    )
    assert project is not None and factory_turned_on(settings.snapshot(project))
    assert project.config["model"] == "m1"
    lead = identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.is_lead
    # The Lead is the durable opt-in marker, so it cannot be retired separately.
    with pytest.raises(OmnigentError) as conflict:
        identities.delete_identity(project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER)
    assert conflict.value.code == ErrorCode.CONFLICT
    enabled_again = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert enabled_again is not None
    assert enabled_again.config["factory"] == {"enabled": True, "future_setting": {"keep": 1}}
    # Turning Factory off and on keeps both the Lead and previously approved settings.
    off = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": False})
    assert off is not None and not factory_turned_on(settings.snapshot(off))
    restored = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert restored is not None
    assert restored.config["factory"]["future_setting"] == {"keep": 1}
    assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) == lead
    assert settings.update(uuid.uuid4().hex, actor_user_id=OWNER, changes={}) is None
    assert settings.update("not-an-id", actor_user_id=OWNER, changes={}) is None


def test_first_enable_rolls_back_when_inserting_the_lead_fails(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid.uuid4().hex
    before = projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    insert_lead = project_settings.insert_lead_if_missing

    def fail_after_insert(session: Session, project_id: str) -> None:
        insert_lead(session, project_id)
        raise RuntimeError("Lead insertion failed")

    monkeypatch.setattr(project_settings, "insert_lead_if_missing", fail_after_insert)
    with pytest.raises(RuntimeError, match="Lead insertion failed"):
        settings.update(
            project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Ship it"}
        )

    unchanged = projects.get(project_id, user_id=OWNER)
    assert unchanged == before
    assert unchanged is not None and unchanged.config == {"model": "m1"}
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    assert not factory_turned_on(settings.snapshot(unchanged))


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


@pytest.mark.parametrize("enabled", [True, False])
def test_concurrent_generic_config_save_keeps_the_owners_factory_setting(
    db_uri: str,
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    if projects._engine.dialect.name == "sqlite":
        pytest.skip("SQLite's immediate transactions already serialize project writes")
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    if not enabled:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})

    generic_read = threading.Event()
    owner_attempted = threading.Event()
    owner_finished = threading.Event()
    writer = threading.local()
    original_get = Session.get

    def get(session: Session, entity: Any, *args: Any, **kwargs: Any) -> Any:
        row = original_get(session, entity, *args, **kwargs)
        if entity is SqlProject and getattr(writer, "generic", False):
            generic_read.set()
            assert owner_attempted.wait(10)
            # Give the owner time to commit if the generic reader has no lock.
            # With the lock, the owner must wait until this save commits.
            owner_finished.wait(1)
        return row

    monkeypatch.setattr(Session, "get", get)

    def generic_save() -> None:
        with workspace_scope(0), account_checks_scope(False):
            writer.generic = True
            assert projects.update(project_id, user_id=OWNER, config={"model": "m2"})

    def owner_save() -> None:
        with workspace_scope(0), account_checks_scope(False):
            assert generic_read.wait(10)
            owner_attempted.set()
            try:
                assert settings.update(
                    project_id, actor_user_id=OWNER, changes={"enabled": enabled}
                )
            finally:
                owner_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        generic = pool.submit(generic_save)
        owner = pool.submit(owner_save)
        generic.result(timeout=30)
        owner.result(timeout=30)

    saved = projects.get(project_id, user_id=OWNER)
    assert saved is not None
    assert saved.config == {"model": "m2", "factory": {"enabled": enabled}}
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    if enabled:
        assert identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None


@pytest.mark.parametrize(
    ("enabled", "has_lead", "expected", "lookups"),
    [
        (None, False, False, 0),
        (False, True, False, 0),
        (True, False, False, 1),
        (True, True, True, 1),
    ],
)
def test_factory_opt_in_requires_the_lead_and_checks_it_once_per_snapshot(
    projects: SqlAlchemyProjectStore,
    settings: SqlAlchemyFactorySettingsStore,
    enabled: bool | None,
    has_lead: bool,
    expected: bool,
    lookups: int,
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER)
    if has_lead:
        settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    config = {} if enabled is None else {"factory": {"enabled": enabled}}
    # Simulate a config accepted by an older server, without using the owner enable path.
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(config=encode_config(config))
        )
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "FROM project_identities" in statement:
            statements.append(statement)

    sa.event.listen(projects._engine, "before_cursor_execute", record)
    try:
        snapshot = settings.snapshot(project)
        for _ in range(3):
            assert factory_turned_on(snapshot) is expected
        assert len(statements) == lookups
        # A fresh settings read gets its own lookup rather than a process-wide cache.
        assert factory_turned_on(settings.snapshot(project)) is expected
        assert len(statements) == 2 * lookups
    finally:
        sa.event.remove(projects._engine, "before_cursor_execute", record)
    assert all(
        f"project_identities.{key} =" in statement
        for statement in statements
        for key in ("workspace_id", "project_id", "id")
    )


def test_first_owner_enable_replaces_keys_left_by_an_older_server(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Board", OWNER, config={"model": "m1"})
    before = projects.get(project_id, user_id=OWNER)
    for changes in (
        {"mandate": "Saved", "future_setting": {"keep": 1}},
        {"enabled": False},
        {},
    ):
        with pytest.raises(OmnigentError) as refused:
            settings.update(project_id, actor_user_id=OWNER, changes=changes)
        assert refused.value.code == ErrorCode.CONFLICT
        assert str(refused.value) == (
            "Turn Factory on for the project before changing its Factory settings."
        )
        assert projects.get(project_id, user_id=OWNER) == before
        assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    first = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert first is not None and first.config == {"model": "m1", "factory": {"enabled": True}}

    # A separate project still needs cleanup of a namespace accepted by an older server.
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Legacy", OWNER, config={"model": "m1"})
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(
                config=encode_config(
                    {
                        "model": "m1",
                        "factory": {
                            "enabled": True,
                            "readers_v2": ["untrusted"],
                            "mandate": "old",
                        },
                    }
                )
            )
        )
    enabled = settings.update(
        project_id, actor_user_id=OWNER, changes={"enabled": True, "mandate": "Owner's choice"}
    )
    assert enabled is not None
    assert enabled.config == {
        "model": "m1",
        "factory": {"enabled": True, "mandate": "Owner's choice"},
    }
    assert factory_turned_on(settings.snapshot(enabled))
    updated = settings.update(
        project_id, actor_user_id=OWNER, changes={"future_setting": {"keep": 1}}
    )
    assert updated is not None
    assert updated.config["factory"] == {
        "enabled": True,
        "mandate": "Owner's choice",
        "future_setting": {"keep": 1},
    }


def test_get_lead_cannot_enable_settings_left_by_an_older_server(
    projects: SqlAlchemyProjectStore, settings: SqlAlchemyFactorySettingsStore
) -> None:
    project_id = uuid.uuid4().hex
    projects.create(project_id, "Legacy", OWNER)
    config = {"factory": {"enabled": True, "mandate": "stale"}}
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == 0, SqlProject.id == project_id)
            .values(config=encode_config(config))
        )
    with pytest.raises(OmnigentError) as refused:
        settings._identities.get_lead(project_id, actor_user_id=OWNER)
    assert refused.value.code == ErrorCode.CONFLICT
    assert str(refused.value) == "Turn Factory on for the project first; that creates its Lead."
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is None
    unchanged = projects.get(project_id, user_id=OWNER)
    assert unchanged is not None and unchanged.config == config
    assert not factory_turned_on(settings.snapshot(unchanged))

    enabled = settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    assert enabled is not None and enabled.config == {"factory": {"enabled": True}}
    assert settings._identities.get_identity(project_id, LEAD_IDENTITY_UUID) is not None
    assert factory_turned_on(settings.snapshot(enabled))


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield
