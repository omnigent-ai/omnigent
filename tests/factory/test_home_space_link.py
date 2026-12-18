"""Linking a Space to a project's Home tab, against the real stores and no server."""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.home_space import link_home_space
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_MANAGE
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
