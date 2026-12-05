"""The beta gate: a project's opt-in, read at most once per TTL, and the flag on every call."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import runtime as runtime_module
from omnigent.factory.beta.store import USER_SCOPE_PREFIX, WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import BETA_GATE_TTL_SECONDS, FactoryRuntime
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory.conftest import FakeClock

pytestmark = pytest.mark.usefixtures("_beta_registry")

ALICE = "alice@example.com"


class _Flag:
    def __init__(self) -> None:
        self.on = True
        self.asked: list[str | None] = []

    def __call__(self, owner_id: str | None) -> bool:
        self.asked.append(owner_id)
        return self.on


@pytest.fixture
def flag() -> _Flag:
    return _Flag()


@pytest.fixture
def runtime(db_uri: str, clock: FakeClock, flag: _Flag) -> Iterator[FactoryRuntime]:
    factory = FactoryRuntime(
        db_uri,
        enabled_for=flag,
        access_provider=DefaultProjectAccessProvider(),
        monotonic=clock,
    )
    yield factory
    factory.close()


def _project(db_uri: str, *, opted_in: bool) -> str:
    project_id = uuid.uuid4().hex
    project = SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id}", None)
    if opted_in:
        _turn(db_uri, project.id, on=True)
    return project.id


def _turn(db_uri: str, project_id: str, *, on: bool) -> None:
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=None, changes={"enabled": on})


def _project_reads(statements: list[str]) -> int:
    return sum("FROM projects" in statement for statement in statements)


def test_a_project_is_read_once_per_ttl_and_the_flag_asked_every_call(
    runtime: FactoryRuntime, db_uri: str, clock: FakeClock, flag: _Flag
) -> None:
    project = _project(db_uri, opted_in=False)
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        assert runtime.beta_open(project) is False
        assert runtime.beta_open(project) is False
    assert _project_reads(statements) == 1
    _turn(db_uri, project, on=True)
    assert runtime.beta_open(project) is False
    clock.now += BETA_GATE_TTL_SECONDS
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        assert runtime.beta_open(project) is True
        assert runtime.beta_open(project) is True
        # Turning the flag off closes the gate at once, with no read.
        flag.on = False
        assert runtime.beta_open(project) is False
    assert _project_reads(statements) == 1
    flag.on = True
    # Any project read refreshes what the gate knows, so this pod sees an opt-out now.
    _turn(db_uri, project, on=False)
    runtime.project(project)
    assert runtime.beta_open(project) is False


def test_a_missing_or_deleted_project_stays_closed(
    runtime: FactoryRuntime, db_uri: str, clock: FakeClock
) -> None:
    missing = uuid.uuid4().hex
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        assert runtime.beta_open(missing) is False
        assert runtime.beta_open(missing) is False
    assert _project_reads(statements) == 1
    project = _project(db_uri, opted_in=True)
    assert runtime.beta_open(project) is True
    entity = runtime.project(project)
    assert entity is not None and runtime.delete_project_data(entity) is True
    # A delete closes the gate on this pod before the project row goes.
    assert runtime.beta_open(project) is False


def test_reserved_scopes_ask_the_flag_for_the_caller_with_no_read(
    runtime: FactoryRuntime, db_uri: str, flag: _Flag
) -> None:
    scope = USER_SCOPE_PREFIX + "a" * 16
    with (
        recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements,
        account_authority_scope(ALICE, "generation"),
    ):
        assert runtime.beta_open(scope) is True
        assert runtime.beta_open(WORKSPACE_SCOPE) is True
    assert statements == [] and flag.asked == [ALICE, ALICE]
    flag.on = False
    assert runtime.beta_open(scope) is False


def test_the_gate_remembers_a_bounded_number_of_projects(
    runtime: FactoryRuntime, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "BETA_GATE_CACHE_MAX", 2)
    projects = [_project(db_uri, opted_in=True) for _ in range(3)]
    for project in projects:
        assert runtime.beta_open(project) is True
    assert [key[1] for key in runtime._gate_cache] == projects[1:]


def test_the_runtime_s_beta_store_asks_this_gate(
    runtime: FactoryRuntime, db_uri: str, clock: FakeClock
) -> None:
    project = _project(db_uri, opted_in=False)
    assert runtime.beta.put_doc(project, "note", "k", {"v": 1}) is False
    _turn(db_uri, project, on=True)
    clock.now += BETA_GATE_TTL_SECONDS
    assert runtime.beta.put_doc(project, "note", "k", {"v": 1}) is True
    assert runtime.beta.get_doc(project, "note", "k") is not None
