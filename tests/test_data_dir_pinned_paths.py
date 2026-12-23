"""Regression coverage for paths pinned to ``~/.omnigent``.

Every machine-local path must honor ``OMNIGENT_DATA_DIR`` instead of
resolving ``Path.home() / ".omnigent"`` directly. These tests exercise
each previously pinned site at call time; they fail while the site
ignores the env override. ``tests/conftest.py`` sets
``OMNIGENT_DATA_DIR`` globally for test isolation, so the override is
ambient for most tests here — only the unset-default assertions clear
it explicitly.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture()
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``OMNIGENT_DATA_DIR`` at a per-test directory and return it."""
    target = tmp_path / "data-dir"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(target))
    return target


def test_update_check_cache_uses_data_dir(isolated_data_dir: Path) -> None:
    """The update-check cache resolves under ``$OMNIGENT_DATA_DIR`` at call time."""
    from omnigent import update_check

    assert update_check._cache_dir() == isolated_data_dir
    assert update_check._cache_file() == isolated_data_dir / ".update_check.json"


def test_update_check_cache_default_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the override the update-check cache stays at ``~/.omnigent``."""
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)
    from omnigent import update_check

    assert update_check._cache_dir() == Path.home() / ".omnigent"
    assert update_check._cache_file() == Path.home() / ".omnigent" / ".update_check.json"


def test_update_check_write_goes_to_data_dir(isolated_data_dir: Path) -> None:
    """``_write_cache`` lands under the data dir, not ``~/.omnigent``."""
    from omnigent.update_check import _CacheEntry, _read_cache, _write_cache

    entry = _CacheEntry(last_check_epoch=1716100000.0, commits_behind=5, head_sha="abc123")
    _write_cache(entry)
    assert (isolated_data_dir / ".update_check.json").exists()
    result = _read_cache()
    assert result is not None
    assert result.commits_behind == 5


def test_dictation_model_dirs_use_data_dir(isolated_data_dir: Path) -> None:
    """Downloaded dictation model dirs live under ``$OMNIGENT_DATA_DIR``."""
    from omnigent.server import dictation

    assert dictation._asr_dir() == isolated_data_dir / "models" / "dictation" / "asr"
    assert dictation._punct_dir() == isolated_data_dir / "models" / "dictation" / "punct"


def test_dictation_model_dirs_default_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the override the dictation dirs stay under ``~/.omnigent``."""
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)
    monkeypatch.delenv("OMNIGENT_DICTATION_MODEL_DIR", raising=False)
    monkeypatch.delenv("OMNIGENT_DICTATION_PUNCT_DIR", raising=False)
    from omnigent.server import dictation

    assert dictation._asr_dir() == Path.home() / ".omnigent" / "models" / "dictation" / "asr"
    assert dictation._punct_dir() == Path.home() / ".omnigent" / "models" / "dictation" / "punct"


def test_event_tape_debug_dir_uses_data_dir(isolated_data_dir: Path) -> None:
    """The JSONL event tape dir lives under ``$OMNIGENT_DATA_DIR``."""
    from omnigent.repl._event_tape import open_event_log

    path = open_event_log("sess_test123")
    try:
        assert path.parent == isolated_data_dir / "debug"
    finally:
        path.unlink(missing_ok=True)


def test_runner_id_path_uses_data_dir(isolated_data_dir: Path) -> None:
    """The stable runner-id cache lives under ``$OMNIGENT_DATA_DIR``."""
    from omnigent.runner import identity

    assert identity._default_runner_id_path() == isolated_data_dir / "runners" / "runner_id"


def test_runner_id_path_default_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the override the runner id stays under ``~/.omnigent``."""
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)
    from omnigent.runner import identity

    assert (
        identity._default_runner_id_path() == Path.home() / ".omnigent" / "runners" / "runner_id"
    )


def test_global_agents_dir_uses_data_dir(isolated_data_dir: Path) -> None:
    """User-level agent YAMLs are materialized under ``$OMNIGENT_DATA_DIR``."""
    from omnigent import cli

    assert cli._global_agents_dir() == isolated_data_dir / "agents"


def test_codex_model_probe_home_uses_data_dir(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The codex model-probe CODEX_HOME cache honors ``OMNIGENT_DATA_DIR``."""
    from omnigent.harnesses.codex_native import app_server

    monkeypatch.setenv("CODEX_HOME", str(isolated_data_dir / "codex-home-src"))
    home = app_server._probe_codex_home([])
    assert str(home).startswith(str(isolated_data_dir)), home
    assert "codex-model-probe" in str(home)


def test_model_catalog_store_uses_data_dir(isolated_data_dir: Path) -> None:
    """The model-catalog store root honors ``OMNIGENT_DATA_DIR``."""
    from omnigent.models import model_catalog_store

    path = model_catalog_store.catalog_path("claude-native", "fp")
    assert path == isolated_data_dir / "cache" / "model-catalogs" / "claude-native-fp.json"
