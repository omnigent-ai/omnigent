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
@pytest.mark.parametrize("other_first", [False, True])
@pytest.mark.parametrize("identifiable_store", [False, True])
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
    other_first: bool,
    identifiable_store: bool,
) -> None:
    database_dir = tmp_path if inside else tmp_path_factory.mktemp("outside")
    other_dir = tmp_path_factory.mktemp("other") if inside else tmp_path
    engines = []
    directories = [other_dir, database_dir] if other_first else [database_dir, other_dir]
    try:
        for directory in directories:
            with monkeypatch.context() as changed_directory:
                changed_directory.chdir(directory)
                opened_engine = sa.create_engine(database_uri)
                engines.append(opened_engine)
                with opened_engine.connect() as connection:
                    connection.exec_driver_sql("SELECT 1")
        engine = engines[1 if other_first else 0]
        pool = engine.pool
        store = SimpleNamespace(engine=engine) if identifiable_store else object()
        if not store_only:
            monkeypatch.setitem(db_utils._engine_cache, database_uri, engine)
        monkeypatch.setitem(workflows._stores, database_uri, store)

        if not inside:
            monkeypatch.chdir(tmp_path)
        root_conftest._release_test_databases(tmp_path)

        assert (database_uri in workflows._stores) is not (inside and identifiable_store)
        if not store_only:
            assert (database_uri in db_utils._engine_cache) is not inside
            assert (engine.pool is not pool) is inside
    finally:
        for opened_engine in engines:
            opened_engine.dispose()


@pytest.mark.parametrize("inside_first", [False, True])
def test_release_classifies_stores_separately_from_the_cached_engine(
    root_conftest: ModuleType,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    inside_first: bool,
) -> None:
    database_uri = "sqlite:///shared.db"
    outside_dir = tmp_path_factory.mktemp("outside")
    engines = {}
    try:
        for directory in [tmp_path, outside_dir] if inside_first else [outside_dir, tmp_path]:
            with monkeypatch.context() as changed_directory:
                changed_directory.chdir(directory)
                engine = sa.create_engine(database_uri)
                engines[directory] = engine
                with engine.connect() as connection:
                    connection.exec_driver_sql("SELECT 1")
        inside_engine, outside_engine = engines[tmp_path], engines[outside_dir]
        outside_pool = outside_engine.pool
        monkeypatch.setitem(db_utils._engine_cache, database_uri, outside_engine)
        monkeypatch.setitem(
            workflows._stores,
            database_uri,
            SimpleNamespace(_session=SimpleNamespace(engine=inside_engine)),
        )
        monkeypatch.setitem(
            session_journal._stores,
            database_uri,
            SimpleNamespace(_session=SimpleNamespace(engine=outside_engine)),
        )
        monkeypatch.setitem(
            user_settings_store._stores, database_uri, SimpleNamespace(_engine=inside_engine)
        )
        monkeypatch.setitem(
            session_pull_requests._stores,
            (database_uri, None),
            SimpleNamespace(_session=SimpleNamespace(engine=outside_engine)),
        )
        # Distinct PR cache entries can retain different engines for the same URL.
        inside_pr_key = (database_uri, "sqlite:///labels.db")
        monkeypatch.setitem(
            session_pull_requests._stores,
            inside_pr_key,
            SimpleNamespace(_session=SimpleNamespace(engine=inside_engine)),
        )
        monkeypatch.chdir(outside_dir)

        root_conftest._release_test_databases(tmp_path)

        assert db_utils._engine_cache[database_uri] is outside_engine
        assert outside_engine.pool is outside_pool
        assert database_uri not in workflows._stores
        assert database_uri in session_journal._stores
        assert database_uri not in user_settings_store._stores
        assert (database_uri, None) in session_pull_requests._stores
        assert inside_pr_key not in session_pull_requests._stores
    finally:
        for engine in engines.values():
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
