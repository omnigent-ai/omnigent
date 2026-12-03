"""The root conftest releases the cached databases that a test opened in its ``tmp_path``."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import sqlalchemy as sa

from omnigent.db import utils as db_utils
from omnigent.server import session_journal, session_pull_requests, workflows
from omnigent.stores import user_settings_store


@pytest.fixture
def root_conftest(request: pytest.FixtureRequest) -> ModuleType:
    """Return the already-loaded root conftest, which pytest registers under its path."""
    return request.config.pluginmanager.get_plugin(str(Path(__file__).parents[1] / "conftest.py"))


def test_release_closes_only_the_databases_inside_the_test_directory(
    root_conftest: ModuleType,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inside_uri = f"sqlite:///{tmp_path / 'nested' / 'app.db'}"
    # The engine cache no longer lists this one, as after ``clear_engine_cache()``.
    store_only_uri = f"sqlite:///{tmp_path / 'store-only.db'}"
    outside_uri = f"sqlite:///{tmp_path_factory.mktemp('shared') / 'app.db'}"
    inside_engine = sa.create_engine(inside_uri)
    inside_pool = inside_engine.pool
    monkeypatch.setitem(db_utils._engine_cache, inside_uri, inside_engine)
    monkeypatch.setitem(db_utils._engine_cache, outside_uri, sa.create_engine(outside_uri))
    monkeypatch.setitem(db_utils._engine_cache, "sqlite://", sa.create_engine("sqlite://"))
    monkeypatch.setitem(workflows._stores, inside_uri, object())
    monkeypatch.setitem(session_pull_requests._stores, (inside_uri, None), object())
    monkeypatch.setitem(user_settings_store._stores, store_only_uri, object())
    monkeypatch.setitem(user_settings_store._stores, outside_uri, object())

    root_conftest._release_test_databases(tmp_path)

    assert inside_uri not in db_utils._engine_cache
    assert inside_engine.pool is not inside_pool, "the released engine was not disposed"
    assert inside_uri not in workflows._stores
    assert (inside_uri, None) not in session_pull_requests._stores
    assert store_only_uri not in user_settings_store._stores
    assert outside_uri in db_utils._engine_cache
    assert "sqlite://" in db_utils._engine_cache
    assert outside_uri in user_settings_store._stores


def test_teardown_releases_the_test_directory_even_when_teardown_fails(
    root_conftest: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released: list[Path] = []
    monkeypatch.setattr(root_conftest, "_release_test_databases", released.append)

    teardown = root_conftest.pytest_runtest_teardown_release_databases(
        SimpleNamespace(funcargs={"tmp_path": tmp_path})
    )
    next(teardown)
    with pytest.raises(RuntimeError, match="fixture teardown failed"):
        teardown.throw(RuntimeError("fixture teardown failed"))
    assert released == [tmp_path]

    without_tmp_path = root_conftest.pytest_runtest_teardown_release_databases(
        SimpleNamespace(funcargs={})
    )
    next(without_tmp_path)
    with pytest.raises(StopIteration):
        without_tmp_path.send(None)
    assert released == [tmp_path]


@pytest.mark.parametrize(
    "module", [session_pull_requests, session_journal, workflows, user_settings_store]
)
def test_cached_database_urls_returns_a_snapshot(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_uri = "sqlite:///app.db"
    other_uri = "sqlite:///other.db"
    keys = (
        [(database_uri, other_uri), (database_uri, None)]
        if module is session_pull_requests
        else [database_uri, other_uri]
    )
    monkeypatch.setattr(module, "_stores", dict.fromkeys(keys, object()))

    urls = module.cached_database_urls()
    assert urls == {database_uri, other_uri}
    module.clear_store_cache(database_uri)
    assert urls == {database_uri, other_uri}
    assert database_uri not in module.cached_database_urls()


@pytest.mark.parametrize(
    "database_uri",
    ["sqlite:///relative.db", "sqlite:///relative.db?timeout=20&check_same_thread=false"],
)
@pytest.mark.parametrize("store_only", [False, True])
@pytest.mark.parametrize("inside", [False, True])
def test_release_matches_relative_databases_after_changing_directory(
    root_conftest: ModuleType,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    store_only: bool,
    inside: bool,
    database_uri: str,
) -> None:
    database_dir = tmp_path if inside else tmp_path_factory.mktemp("outside")
    with monkeypatch.context() as changed_directory:
        changed_directory.chdir(database_dir)
        engine = sa.create_engine(database_uri)
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    pool = engine.pool
    if not store_only:
        monkeypatch.setitem(db_utils._engine_cache, database_uri, engine)
    monkeypatch.setitem(workflows._stores, database_uri, SimpleNamespace(engine=engine))

    try:
        if not inside:
            monkeypatch.chdir(tmp_path)
        root_conftest._release_test_databases(tmp_path)

        assert (database_uri in workflows._stores) is not inside
        if not store_only:
            assert (database_uri in db_utils._engine_cache) is not inside
            assert (engine.pool is not pool) is inside
    finally:
        engine.dispose()


def test_pytest_registers_the_teardown_wrapper(
    root_conftest: ModuleType, pytestconfig: pytest.Config
) -> None:
    implementations = pytestconfig.pluginmanager.hook.pytest_runtest_teardown.get_hookimpls()
    matches = [
        implementation
        for implementation in implementations
        if implementation.function is root_conftest.pytest_runtest_teardown_release_databases
    ]
    assert len(matches) == 1
    assert matches[0].wrapper
