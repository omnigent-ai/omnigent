"""An upgrade succeeds only when the installed version moves past the old one."""

from __future__ import annotations

import pytest

from omnigent.harness_install_spec import HarnessInstallSpec
from omnigent.onboarding import harness_install


@pytest.fixture
def installer_stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Stub the installer run and the version probe; the returned dict holds the version."""
    state = {"version": "0.160.0"}
    monkeypatch.setattr(
        harness_install,
        "harness_install_spec",
        lambda key: HarnessInstallSpec("Codex", "codex", "@openai/codex", min_version="0.137.0"),
    )
    monkeypatch.setattr(harness_install, "harness_install_command", lambda key: ["npm"])
    monkeypatch.setattr(harness_install.shutil, "which", lambda name: "/bin/npm")
    monkeypatch.setattr(harness_install, "_run_installer", lambda cmd, *, timeout: (0, ""))
    monkeypatch.setattr(harness_install, "invalidate_harness_probe_caches", lambda: None)
    monkeypatch.setattr(harness_install, "resolve_cli_binary", lambda binary: "/bin/codex")
    monkeypatch.setattr(
        harness_install, "harness_cli_installed", lambda key: state["version"] != "0.100.0"
    )
    monkeypatch.setattr(
        harness_install, "harness_cli_version", lambda key: (state["version"], ">=0.137.0")
    )
    return state


def test_upgrade_fails_when_the_installer_leaves_the_same_version(
    installer_stubs: dict[str, str],
) -> None:
    result = harness_install.try_install_harness_cli("openai", previous_version="0.160.0")
    assert result.installed is False
    assert result.reason is not None
    assert "still 0.160.0" in result.reason


def test_upgrade_succeeds_when_the_version_advances(installer_stubs: dict[str, str]) -> None:
    installer_stubs["version"] = "0.170.0"
    result = harness_install.try_install_harness_cli("openai", previous_version="0.160.0")
    assert result == harness_install.HarnessInstallResult(True, None)


def test_install_without_a_previous_version_keeps_the_existing_check(
    installer_stubs: dict[str, str],
) -> None:
    result = harness_install.try_install_harness_cli("openai")
    assert result.installed is True
