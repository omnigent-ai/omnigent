"""Linking a Space to a project's Home tab, against the real stores and no server."""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.home_space import link_home_space
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.spaces.access import account_space_registration
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.test_factory_lead_home_space_set import NO_SPACE, _space, _state

OWNER = "owner@example.test"
NOT_ELIGIBLE = "published Space of the owner's"


@pytest.fixture
def runtime(db_uri: str) -> Iterator[FactoryRuntime]:
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner_id: True,
        may_be_enabled=lambda: True,
        access_provider=SqlProjectShareProvider(db_uri),
    )
    yield factory
    factory.close()


@pytest.fixture
def spaces(tmp_path: Path) -> LocalSpaceStore:
    return LocalSpaceStore(str(tmp_path / "spaces"))


def _project(db_uri: str, owner: str) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", owner)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=owner, changes={"enabled": True, "mandate": "Ship weekly."}
    )
    return project_id


def _link(
    runtime: FactoryRuntime,
    project_id: str,
    owner: str,
    spaces: LocalSpaceStore,
    space_id: str,
    registration: str | None,
) -> dict[str, object]:
    project = runtime.project(project_id)
    assert project is not None
    caller = FactoryCaller(
        user_id=owner, project=project, level=LEVEL_MANAGE, source_session_id=uuid.uuid4().hex
    )
    return link_home_space(
        runtime,
        caller,
        project,
        space_id=space_id,
        space_store=spaces,
        spaces_on=True,
        registration=registration,
    )


def _linked(runtime: FactoryRuntime, project_id: str) -> object:
    project = runtime.project(project_id)
    assert project is not None
    return factory_settings(project.config).get("home_space_id")


@pytest.mark.parametrize("kind", ["missing", "not owned", "template", "unpublished"])
def test_the_space_must_be_the_owners_published_non_template(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore, kind: str
) -> None:
    project_id = _project(db_uri, OWNER)
    good = _space(spaces, owner=OWNER)
    _link(runtime, project_id, OWNER, spaces, good, None)
    space = {
        "missing": NO_SPACE,
        "not owned": _space(spaces, owner="other@example.test"),
        "template": _space(spaces, owner=OWNER, template=True),
        "unpublished": _space(spaces, owner=OWNER, published=False),
    }[kind]
    with pytest.raises(OmnigentError, match=NOT_ELIGIBLE):
        _link(runtime, project_id, OWNER, spaces, space, None)
    assert _linked(runtime, project_id) == good


def test_only_a_space_of_the_owners_current_registration_links(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    """The owner is a registered account; a Space under an earlier registration of the same
    user ID is another account's."""
    owner = "erin@example.test"
    SqlAlchemyAccountStore(db_uri).create_user_with_password(owner, "hash")
    registration = account_space_registration(SqlAlchemyPermissionStore(db_uri), owner)
    assert registration is not None
    earlier = spaces.create(owner, "old overview", owner_registration="r1")
    current = spaces.create(owner, "overview", owner_registration=registration)
    for space in (earlier, current):
        _state(spaces, space.id).create(
            "publication", "current", {"revision_id": "r1"}, "p", owner
        )
    project_id = _project(db_uri, owner)

    with pytest.raises(OmnigentError, match=NOT_ELIGIBLE):
        _link(runtime, project_id, owner, spaces, earlier.id, registration)
    assert _linked(runtime, project_id) is None
    _link(runtime, project_id, owner, spaces, current.id, registration)
    assert _linked(runtime, project_id) == current.id


def test_a_change_the_owner_commits_before_the_write_is_what_gets_replaced(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    """A project read while A was linked, then the owner's own change to B: the receipt
    names B, the Space the write actually replaced."""
    project_id = _project(db_uri, OWNER)
    first, owner_pick, chosen = (_space(spaces, name, owner=OWNER) for name in "abc")
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": first})
    stale = runtime.project(project_id)
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": owner_pick})
    caller = FactoryCaller(
        user_id=OWNER, project=stale, level=LEVEL_MANAGE, source_session_id=uuid.uuid4().hex
    )
    result = link_home_space(
        runtime,
        caller,
        stale,
        space_id=chosen,
        space_store=spaces,
        spaces_on=True,
        registration=None,
    )
    assert result["previous_home_space_id"] == owner_pick
    assert _linked(runtime, project_id) == chosen


def test_a_project_others_can_edit_is_refused(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    project_id = _project(db_uri, OWNER)
    project = runtime.project(project_id)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, "bob@example.test", LEVEL_EDIT, actor=OWNER)
    with pytest.raises(OmnigentError, match="others can edit"):
        _link(runtime, project_id, OWNER, spaces, _space(spaces, owner=OWNER), None)
    assert _linked(runtime, project_id) is None


def test_a_failed_grant_read_refuses(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    """The database fails when the real sharing provider reads grants."""
    project_id = _project(db_uri, OWNER)
    space = _space(spaces, owner=OWNER)
    engine = get_or_create_engine(db_uri)

    def fail_grant_reads(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        if "project_shares" in statement:
            raise RuntimeError("database unavailable")

    sa.event.listen(engine, "before_cursor_execute", fail_grant_reads)
    try:
        with pytest.raises(OmnigentError, match="couldn't be checked"):
            _link(runtime, project_id, OWNER, spaces, space, None)
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_grant_reads)
    assert _linked(runtime, project_id) is None
