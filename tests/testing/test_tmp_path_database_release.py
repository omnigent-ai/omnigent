"""The root conftest releases the cached databases that a test opened in its ``tmp_path``."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import sqlalchemy as sa

from omnigent.db import utils as db_utils
from omnigent.server import session_pull_requests, workflows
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
