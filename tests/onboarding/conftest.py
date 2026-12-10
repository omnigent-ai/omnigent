"""Shared fixtures for the onboarding test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.onboarding import harness_install


@pytest.fixture(autouse=True)
def _clear_probe_caches() -> None:
    """Isolate the module-level CLI probe caches between tests.

    ``harness_cli_logged_in`` / ``_harness_cli_version_string`` cache
    verdicts process-wide; a positive cached by one test's fake probe
    would leak into the next test's counting assertions.
    """
    harness_install._LOGIN_PROBE_CACHE.clear()
    harness_install._VERSION_PROBE_CACHE.clear()


@pytest.fixture
def databricks_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``DATABRICKS_CONFIG_FILE`` at an existing, empty config file."""
    path = tmp_path / ".databrickscfg"
    path.touch()
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(path))
    return path
