"""Guard Home linking permissions and Space eligibility against real stores, without a server."""

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.home_space import link_home_space, suggest_home_space
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.spaces.access import account_space_registration
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.space_store import Space
from omnigent.stores.space_store.local import LocalSpaceStore
from tests._helpers.space_seed import publish_space, published_space, template_space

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


# These are the tool's authorization rules (the Space must exist, be the owner's, published and
# not a template); each stays covered on purpose.
@pytest.mark.parametrize("kind", ["missing", "template", "unpublished"])
def test_a_missing_template_or_unpublished_space_cannot_be_linked(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore, kind: str
) -> None:
    project_id = _project(db_uri, OWNER)
    good = published_space(spaces, owner=OWNER)
    _link(runtime, project_id, OWNER, spaces, good, None)
    space = {
        "missing": "0" * 32,
        "template": template_space(spaces, owner=OWNER),
        "unpublished": spaces.create(OWNER, "draft").id,
    }[kind]
    with pytest.raises(OmnigentError, match=NOT_ELIGIBLE):
        _link(runtime, project_id, OWNER, spaces, space, None)
    assert _linked(runtime, project_id) == good


def test_a_space_of_another_owner_cannot_be_linked(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    project_id = _project(db_uri, OWNER)
    good = published_space(spaces, owner=OWNER)
    _link(runtime, project_id, OWNER, spaces, good, None)
    with pytest.raises(OmnigentError, match=NOT_ELIGIBLE):
        _link(
            runtime,
            project_id,
            OWNER,
            spaces,
            published_space(spaces, owner="other@example.test"),
            None,
        )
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
        publish_space(spaces, space.id, owner)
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
    first, owner_pick, chosen = (published_space(spaces, name, owner=OWNER) for name in "abc")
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


def test_a_shared_home_changed_after_validation_is_not_relinked(
    db_uri: str,
    runtime: FactoryRuntime,
    spaces: LocalSpaceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = _project(db_uri, OWNER)
    current, owner_pick = (published_space(spaces, name, owner=OWNER) for name in ("a", "b"))
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": current})
    project = runtime.project(project_id)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, "bob@example.test", LEVEL_EDIT, actor=OWNER)
    original_get = spaces.get

    def get_after_owner_change(space_id: str) -> Space | None:
        space = original_get(space_id)
        settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": owner_pick})
        return space

    monkeypatch.setattr(spaces, "get", get_after_owner_change)
    with pytest.raises(OmnigentError, match="The Home space changed") as refused:
        _link(runtime, project_id, OWNER, spaces, current, None)
    assert refused.value.code == ErrorCode.CONFLICT
    assert _linked(runtime, project_id) == owner_pick


def test_a_suggestion_read_while_home_was_linked_is_refused_after_an_unlink(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    """A shared project read while A was its Home, then the owner unlinks A: the stale read
    mustn't let A, which has no build marker, be recorded as the suggestion."""
    project_id = _project(db_uri, OWNER)
    current = published_space(spaces, "a", owner=OWNER)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": current})
    stale = runtime.project(project_id)
    assert stale is not None
    SqlProjectShareProvider(db_uri).grant(stale, "bob@example.test", LEVEL_EDIT, actor=OWNER)
    settings.update(project_id, actor_user_id=OWNER, changes={"home_space_id": None})
    caller = FactoryCaller(
        user_id=OWNER, project=stale, level=LEVEL_MANAGE, source_session_id=uuid.uuid4().hex
    )
    with pytest.raises(OmnigentError, match="already has a Home space") as refused:
        suggest_home_space(
            runtime,
            caller,
            stale,
            space_id=current,
            space_store=spaces,
            spaces_on=True,
            registration=None,
        )
    assert refused.value.code == ErrorCode.CONFLICT
    project = runtime.project(project_id)
    assert project is not None
    assert factory_settings(project.config).get("home_space_suggestion_id") is None


@pytest.mark.parametrize("level", [LEVEL_EDIT, LEVEL_MANAGE])
@pytest.mark.parametrize("has_home", [False, True])
def test_a_shared_project_refuses_an_unrelated_owner_space(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore, level: int, has_home: bool
) -> None:
    project_id = _project(db_uri, OWNER)
    current = published_space(spaces, "Current Home", owner=OWNER) if has_home else None
    if current is not None:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=OWNER, changes={"home_space_id": current}
        )
    project = runtime.project(project_id)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, "bob@example.test", level, actor=OWNER)
    with pytest.raises(OmnigentError, match="others can edit") as refused:
        _link(runtime, project_id, OWNER, spaces, published_space(spaces, owner=OWNER), None)
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert refused.value.message == (
        "The Home space of a project others can edit is the owner's to choose"
    )
    assert _linked(runtime, project_id) == current


def test_a_failed_grant_read_refuses(
    db_uri: str, runtime: FactoryRuntime, spaces: LocalSpaceStore
) -> None:
    """The database fails when the real sharing provider reads grants."""
    project_id = _project(db_uri, OWNER)
    space = published_space(spaces, owner=OWNER)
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


def test_home_space_link_unlink_and_replace_record_metrics_and_audit(
    db_uri: str,
    runtime: FactoryRuntime,
    spaces: LocalSpaceStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent import debug_logging as dl
    from tests._helpers.otlp import capture_otel_counters

    def run_with_bag(fn: Callable[[], Any]) -> dict[str, str]:
        bag: dict[str, str] = {}
        token = dl._audit_attrs_var.set(bag)
        try:
            fn()
            return dict(bag)
        finally:
            dl._audit_attrs_var.reset(token)

    with capture_otel_counters(monkeypatch) as counts:

        def link_counts() -> dict[tuple[tuple[str, str], ...], int]:
            return counts("omnigent.spaces.link.changes")

        project_id = _project(db_uri, OWNER)
        first, second, third = (
            published_space(spaces, name, owner=OWNER) for name in ("one", "two", "three")
        )
        settings = SqlAlchemyFactorySettingsStore(db_uri)

        # Suggestion is not a link and emits neither link audit attrs nor counter increments.
        project = runtime.project(project_id)
        assert project is not None
        suggest_caller = FactoryCaller(
            user_id=OWNER, project=project, level=LEVEL_MANAGE, source_session_id=uuid.uuid4().hex
        )
        bag = run_with_bag(
            lambda: suggest_home_space(
                runtime,
                suggest_caller,
                project,
                space_id=first,
                space_store=spaces,
                spaces_on=True,
                registration=None,
            )
        )
        assert "space_link_action" not in bag
        assert link_counts() == {}

        # No-op unlink (None -> None) audits changed=false and increments no counter.
        bag = run_with_bag(
            lambda: settings.update(
                project_id, actor_user_id=OWNER, changes={"home_space_id": None}
            )
        )
        assert bag == {
            "space_caller": "viewer",
            "space_link_target": "factory_project",
            "space_link_action": "unlink",
            "space_link_changed": "false",
        }
        assert link_counts() == {}

        # Viewer link (None -> first), no-op link (first -> first), replace (first -> second),
        # and unlink (second -> None).
        bag = run_with_bag(
            lambda: settings.update(
                project_id, actor_user_id=OWNER, changes={"home_space_id": first}
            )
        )
        assert bag == {
            "space_id": first,
            "space_caller": "viewer",
            "space_link_target": "factory_project",
            "space_link_action": "link",
            "space_link_changed": "true",
        }
        bag = run_with_bag(
            lambda: settings.update(
                project_id, actor_user_id=OWNER, changes={"home_space_id": first}
            )
        )
        assert bag["space_link_action"] == "link" and bag["space_link_changed"] == "false"

        bag = run_with_bag(
            lambda: settings.update(
                project_id, actor_user_id=OWNER, changes={"home_space_id": second}
            )
        )
        assert bag["space_link_action"] == "replace" and bag["space_link_changed"] == "true"

        # Conflicted unlink emits nothing.
        with pytest.raises(OmnigentError):
            run_with_bag(
                lambda: settings.update(
                    project_id,
                    actor_user_id=OWNER,
                    changes={"home_space_id": None},
                    expected_home_space_id=first,
                )
            )

        # Real DB-boundary retryable commit failure replays the transaction and emits only once.
        class SerializationFailure(Exception):
            sqlstate = "40001"

        commits = 0

        def interrupted(_connection: Any) -> None:
            nonlocal commits
            commits += 1
            if commits == 1:
                raise sa.exc.DBAPIError(
                    "COMMIT", {}, SerializationFailure(1213, "concurrency conflict"), False
                )

        engine = get_or_create_engine(db_uri)
        with monkeypatch.context() as driver:
            if engine.dialect.name != "mysql":
                driver.setattr(engine.dialect, "name", "cockroachdb")
            sa.event.listen(engine, "commit", interrupted)
            try:
                bag = run_with_bag(
                    lambda: settings.update(
                        project_id, actor_user_id=OWNER, changes={"home_space_id": None}
                    )
                )
            finally:
                sa.event.remove(engine, "commit", interrupted)
        assert commits == 2
        assert bag == {
            "space_id": second,
            "space_caller": "viewer",
            "space_link_target": "factory_project",
            "space_link_action": "unlink",
            "space_link_changed": "true",
        }

        # Lead tool links (None -> second) then replaces (second -> third).
        bag = run_with_bag(lambda: _link(runtime, project_id, OWNER, spaces, second, None))
        assert bag == {
            "space_id": second,
            "space_caller": "agent",
            "space_link_target": "factory_project",
            "space_link_action": "link",
            "space_link_changed": "true",
        }
        bag = run_with_bag(lambda: _link(runtime, project_id, OWNER, spaces, third, None))
        assert bag == {
            "space_id": third,
            "space_caller": "agent",
            "space_link_target": "factory_project",
            "space_link_action": "replace",
            "space_link_changed": "true",
        }

        assert link_counts() == {
            (("action", "link"), ("caller", "viewer"), ("target", "factory_project")): 1,
            (("action", "replace"), ("caller", "viewer"), ("target", "factory_project")): 1,
            (("action", "unlink"), ("caller", "viewer"), ("target", "factory_project")): 1,
            (("action", "link"), ("caller", "agent"), ("target", "factory_project")): 1,
            (("action", "replace"), ("caller", "agent"), ("target", "factory_project")): 1,
        }
