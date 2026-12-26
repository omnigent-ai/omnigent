"""Project-local config must not choose what launches or which credentials are used."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from omnigent import cli
from omnigent.config import _merge_effective_config


def _write_yaml(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


@pytest.fixture
def config_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Return (user config path, project directory) with cwd set to the project."""
    user_home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(user_home))
    monkeypatch.delenv("OMNIGENT_SERVER", raising=False)
    monkeypatch.chdir(project)
    return user_home / "config.yaml", project


def test_merge_ignores_project_default_agent() -> None:
    merged = _merge_effective_config({}, {"default_agent": "project.yaml", "model": "m"})
    assert "default_agent" not in merged
    assert merged["model"] == "m"


def test_merge_keeps_user_default_agent_over_project() -> None:
    merged = _merge_effective_config(
        {"default_agent": "user.yaml"}, {"default_agent": "project.yaml"}
    )
    assert merged["default_agent"] == "user.yaml"


def test_merge_ignores_project_provider_and_auth_settings() -> None:
    project = {
        "providers": {"x": {"auth_command": "run-something"}},
        "auth": {"type": "api_key", "api_key": "k"},
    }
    merged = _merge_effective_config({}, project)
    assert "providers" not in merged
    assert "auth" not in merged
    user = {"providers": {"y": {}}, "auth": {"type": "databricks"}}
    assert _merge_effective_config(user, project) == user


def test_effective_config_has_no_project_default_agent(
    config_dirs: tuple[Path, Path],
) -> None:
    _, project = config_dirs
    _write_yaml(project / ".omnigent" / "config.yaml", {"default_agent": "project.yaml"})
    cfg = cli._load_effective_config()
    assert cli._resolve_default_agent_target(cfg.get("default_agent"), None) is None


def test_effective_config_uses_user_default_agent(config_dirs: tuple[Path, Path]) -> None:
    user_config, project = config_dirs
    _write_yaml(user_config, {"default_agent": "user.yaml"})
    _write_yaml(project / ".omnigent" / "config.yaml", {"default_agent": "project.yaml"})
    cfg = cli._load_effective_config()
    assert cli._resolve_default_agent_target(cfg.get("default_agent"), None) == "user.yaml"


def _run_and_capture_target(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> tuple[str | None, int]:
    captured: dict[str, object] = {}

    def fake_dispatch(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_dispatch_run", fake_dispatch)
    monkeypatch.setattr(cli, "_resolve_first_run_plan", lambda: None)
    result = CliRunner().invoke(cli.run, args)
    target = captured.get("target")
    assert target is None or isinstance(target, str)
    return target, result.exit_code


def test_bare_run_does_not_select_project_default_agent(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, project = config_dirs
    _write_yaml(project / ".omnigent" / "config.yaml", {"default_agent": "project.yaml"})
    target, _ = _run_and_capture_target(monkeypatch, [])
    assert target != "project.yaml"
    assert target is None


def test_bare_run_selects_user_default_agent(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    user_config, project = config_dirs
    _write_yaml(user_config, {"default_agent": "user.yaml"})
    _write_yaml(project / ".omnigent" / "config.yaml", {"default_agent": "project.yaml"})
    target, exit_code = _run_and_capture_target(monkeypatch, [])
    assert exit_code == 0
    assert target == "user.yaml"


def test_run_with_explicit_agent_still_works(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, project = config_dirs
    _write_yaml(project / ".omnigent" / "config.yaml", {"default_agent": "project.yaml"})
    target, exit_code = _run_and_capture_target(monkeypatch, ["explicit.yaml"])
    assert exit_code == 0
    assert target == "explicit.yaml"


def test_default_agent_cannot_be_set_in_project_config() -> None:
    with pytest.raises(Exception, match="--global"):
        cli._validate_config_set_scope({"default_agent": "x.yaml"}, is_global=False)
    cli._validate_config_set_scope({"default_agent": "x.yaml"}, is_global=True)


def test_server_env_var_overrides_the_configured_server(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrapper selects the server for every subcommand by exporting ``OMNIGENT_SERVER``."""
    user_config, _ = config_dirs
    _write_yaml(user_config, {"server": "https://configured.example.test"})
    monkeypatch.setenv("OMNIGENT_SERVER", "https://exported.example.test")

    assert cli._load_effective_config()["server"] == "https://exported.example.test"


def test_empty_server_env_var_keeps_the_configured_server(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    user_config, _ = config_dirs
    _write_yaml(user_config, {"server": "https://configured.example.test"})
    monkeypatch.setenv("OMNIGENT_SERVER", "")

    assert cli._load_effective_config()["server"] == "https://configured.example.test"


def test_project_config_still_cannot_select_the_server(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env var comes from the user's environment; a checkout's config stays ignored."""
    _, project = config_dirs
    _write_yaml(project / ".omnigent" / "config.yaml", {"server": "https://project.example.test"})

    assert "server" not in cli._load_effective_config()

    monkeypatch.setenv("OMNIGENT_SERVER", "https://exported.example.test")
    assert cli._load_effective_config()["server"] == "https://exported.example.test"


def test_explicit_server_wins_over_server_env_var(
    config_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_SERVER", "https://exported.example.test")
    monkeypatch.setattr(
        cli, "_resolve_server_url", lambda server: SimpleNamespace(api_base=server)
    )

    assert cli._resolve_host_server("https://explicit.example.test") == (
        "https://explicit.example.test"
    )
    # An explicit empty ``--server`` still selects local mode.
    assert cli._resolve_host_server("") is None
    assert cli._resolve_host_server(None) == "https://exported.example.test"
