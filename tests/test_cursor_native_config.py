"""Cursor settings isolation, shared data, and cold-resume preparation."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.harnesses.cursor_native import config
from omnigent.harnesses.cursor_native.bridge import allow_mcp_tools_in_cli_config


@pytest.fixture
def cursor_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("CURSOR_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    root = tmp_path / "home" / ".cursor"
    root.mkdir(parents=True)
    return root


def test_sessions_seed_once_and_preserve_model_and_effort(cursor_home: Path) -> None:
    original = {"selectedModel": "model-a", "modelParameters": {"model-a": {"effort": "high"}}}
    source = cursor_home / "cli-config.json"
    source.write_text(json.dumps(original))
    first_env = config.prepare_cursor_config_env("first")
    second_env = config.prepare_cursor_config_env("second")
    first = Path(first_env["CURSOR_CONFIG_DIR"])
    second = Path(second_env["CURSOR_CONFIG_DIR"])
    assert first != second
    digest = hashlib.sha256(b"first").hexdigest()[:32]
    assert first == cursor_home.parent.parent / "data" / "cursor-native" / digest / "cursor-config"
    assert json.loads((first / "cli-config.json").read_text()) == original
    assert json.loads((second / "cli-config.json").read_text()) == original
    selected = {"selectedModel": "model-b", "modelParameters": {"model-b": {"effort": "low"}}}
    (first / "cli-config.json").write_text(json.dumps(selected))
    source.write_text('{"selectedModel": "global-new"}')
    assert config.prepare_cursor_config_env("first") == first_env
    assert json.loads((first / "cli-config.json").read_text()) == selected
    assert json.loads((second / "cli-config.json").read_text()) == original
    if os.name != "nt":
        assert first.stat().st_mode & 0o777 == 0o700
        assert first.parent.stat().st_mode & 0o777 == 0o700
        assert (second / "cli-config.json").stat().st_mode & 0o777 == 0o600


def test_missing_config_is_seeded_before_later_global_changes(cursor_home: Path) -> None:
    target = Path(config.prepare_cursor_config_env("session")["CURSOR_CONFIG_DIR"])
    assert json.loads((target / "cli-config.json").read_text()) == {}
    (cursor_home / "cli-config.json").write_text('{"selectedModel": "later"}')
    config.prepare_cursor_config_env("session")
    assert json.loads((target / "cli-config.json").read_text()) == {}


@pytest.mark.parametrize("source_kind", ["default", "xdg", "explicit"])
def test_shares_chats_and_non_model_files_without_redirecting_auth(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch, source_kind: str
) -> None:
    source = cursor_home
    if source_kind == "xdg":
        source = cursor_home.parent / "xdg" / "cursor"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(source.parent))
    elif source_kind == "explicit":
        source = cursor_home.parent / "custom"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(cursor_home.parent / "ignored"))
        monkeypatch.setenv("CURSOR_CONFIG_DIR", str(source))
    source.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CURSOR_DATA_DIR", "/custom/data")
    for name in config._SHARED_CONFIG_FILES:
        (source / name).write_text("{}")
    env = config.prepare_cursor_config_env("session")
    target = Path(env["CURSOR_CONFIG_DIR"])
    assert env["HOME"] == str(cursor_home.parent)
    assert env["CURSOR_DATA_DIR"] == "/custom/data"
    assert (target / "chats").is_symlink()
    assert (target / "chats").resolve() == source / "chats"
    for name in config._SHARED_CONFIG_FILES:
        assert (target / name).resolve() == source / name
        (source / name).write_text('{"updated": true}')
        assert json.loads((target / name).read_text()) == {"updated": True}
    assert not (target / "auth.json").exists()
    # A child launch must seed from the user's root, not inherit its parent's model.
    (source / "cli-config.json").write_text('{"selectedModel": "base"}')
    (target / "cli-config.json").write_text('{"selectedModel": "parent"}')
    child = Path(config.prepare_cursor_config_env("child", env=env)["CURSOR_CONFIG_DIR"])
    assert json.loads((child / "cli-config.json").read_text()) == {"selectedModel": "base"}
    config.prepare_cursor_config_env("session")


def test_mcp_permissions_write_only_session_config(cursor_home: Path) -> None:
    source = cursor_home / "cli-config.json"
    original = '{"selectedModel": "base", "permissions": {"allow": ["Read"]}}'
    source.write_text(original)
    target = Path(config.prepare_cursor_config_env("session")["CURSOR_CONFIG_DIR"])
    allow_mcp_tools_in_cli_config(target)
    settings = json.loads((target / "cli-config.json").read_text())
    assert settings["selectedModel"] == "base"
    assert "Read" in settings["permissions"]["allow"]
    assert "Mcp(omnigent:sys_os_read)" in settings["permissions"]["allow"]
    allow_mcp_tools_in_cli_config(target)
    assert json.loads((target / "cli-config.json").read_text()) == settings
    assert source.read_text() == original
    assert not (target / "cli-config.json.tmp").exists()
    allow_mcp_tools_in_cli_config()
    assert "Mcp(omnigent:sys_os_read)" in json.loads(source.read_text())["permissions"]["allow"]


def test_seed_failure_is_atomic_and_retryable(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (cursor_home / "cli-config.json").write_text('{"selectedModel": "base"}')
    target = config.session_cursor_config_dir("session")
    with monkeypatch.context() as patch:
        patch.setattr(config.os, "replace", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            config.prepare_cursor_config_env("session")
    assert not (target / "cli-config.json").exists()
    assert not list(target.glob(".cli-config.json.*"))
    config.prepare_cursor_config_env("session")
    assert json.loads((target / "cli-config.json").read_text()) == {"selectedModel": "base"}


def test_concurrent_preparation_keeps_complete_private_config(cursor_home: Path) -> None:
    (cursor_home / "cli-config.json").write_text('{"selectedModel": "base"}')
    with ThreadPoolExecutor(max_workers=4) as pool:
        envs = list(pool.map(config.prepare_cursor_config_env, ["session"] * 4))
    assert all(env == envs[0] for env in envs)
    target = Path(envs[0]["CURSOR_CONFIG_DIR"])
    assert not (target / "cli-config.json").is_symlink()
    assert json.loads((target / "cli-config.json").read_text()) == {"selectedModel": "base"}


@pytest.mark.parametrize("windows", [False, True])
def test_chat_link_failure_never_falls_back_to_shared_model_settings(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    monkeypatch.setattr(sys, "platform", "win32" if windows else "linux")
    monkeypatch.setattr(Path, "symlink_to", Mock(side_effect=OSError("no symlinks")))
    monkeypatch.setitem(
        sys.modules,
        "_winapi",
        SimpleNamespace(CreateJunction=Mock(side_effect=OSError("no junctions"))),
    )
    with pytest.raises(RuntimeError, match="Cannot share Cursor chats"):
        config.prepare_cursor_config_env("session")
    assert not (cursor_home / "cli-config.json").exists()
    assert not (config.session_cursor_config_dir("session") / "chats").exists()


def test_windows_uses_junction_and_copies_optional_files(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (cursor_home / "permissions.json").write_text('{"allow": []}')
    target = config.session_cursor_config_dir("session")
    monkeypatch.setattr(sys, "platform", "win32")
    symlink = Path.symlink_to
    monkeypatch.setattr(Path, "symlink_to", Mock(side_effect=OSError("requires privilege")))

    def junction(source: str, destination: str) -> None:
        assert source == str(cursor_home / "chats")
        assert destination == str(target / "chats")
        symlink(Path(destination), Path(source), target_is_directory=True)

    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=junction))
    config.prepare_cursor_config_env("session")
    assert (target / "chats").resolve() == cursor_home / "chats"
    assert not (target / "permissions.json").is_symlink()
    assert json.loads((target / "permissions.json").read_text()) == {"allow": []}


def test_rejects_shared_settings_symlink(cursor_home: Path) -> None:
    target = config.session_cursor_config_dir("session")
    target.mkdir(parents=True)
    (target / "cli-config.json").symlink_to(cursor_home / "cli-config.json")
    with pytest.raises(RuntimeError, match="private file"):
        config.prepare_cursor_config_env("session")


def test_permission_write_failure_preserves_complete_config(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Path(config.prepare_cursor_config_env("session")["CURSOR_CONFIG_DIR"])
    settings = target / "cli-config.json"
    original = settings.read_bytes()
    monkeypatch.setattr(config.os, "replace", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        allow_mcp_tools_in_cli_config(target)
    assert settings.read_bytes() == original
    assert not (target / "cli-config.json.tmp").exists()


def test_writable_cache_and_acp_model_settings_are_seeded_privately(cursor_home: Path) -> None:
    originals = {
        "statsig-cache.json": '{"cached": true}',
        "acp-config.json": '{"selectedModelVariantId": "base"}',
    }
    for filename, content in originals.items():
        (cursor_home / filename).write_text(content)
    first = Path(config.prepare_cursor_config_env("first")["CURSOR_CONFIG_DIR"])
    second = Path(config.prepare_cursor_config_env("second")["CURSOR_CONFIG_DIR"])
    for filename, content in originals.items():
        assert not (first / filename).is_symlink()
        assert (first / filename).read_text() == content
        (first / filename).write_text('{"selectedModelVariantId": "changed"}')
        assert (second / filename).read_text() == content
        assert (cursor_home / filename).read_text() == content
    config.prepare_cursor_config_env("first")
    assert (
        json.loads((first / "acp-config.json").read_text())["selectedModelVariantId"] == "changed"
    )


def test_nested_launch_preserves_a_user_symlinked_chat_root(cursor_home: Path) -> None:
    external_chats = cursor_home.parent / "chat-archive"
    external_chats.mkdir()
    (cursor_home / "chats").symlink_to(external_chats, target_is_directory=True)
    (cursor_home / "cli-config.json").write_text('{"selectedModel": "base"}')
    env = config.prepare_cursor_config_env("parent")
    parent = Path(env["CURSOR_CONFIG_DIR"])
    (parent / "cli-config.json").write_text('{"selectedModel": "parent"}')
    child = Path(config.prepare_cursor_config_env("child", env=env)["CURSOR_CONFIG_DIR"])
    assert (child / "chats").resolve() == external_chats
    assert json.loads((child / "cli-config.json").read_text())["selectedModel"] == "base"
    assert not (external_chats.parent / "chats").exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_rejects_a_chat_link_to_a_different_store(cursor_home: Path, dangling: bool) -> None:
    target = config.session_cursor_config_dir("session")
    target.mkdir(parents=True)
    elsewhere = cursor_home.parent / "elsewhere"
    if not dangling:
        elsewhere.mkdir()
    (target / "chats").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(RuntimeError, match="must remain shared"):
        config.prepare_cursor_config_env("session")


@pytest.mark.parametrize("explicit_env", [False, True])
def test_auxiliary_cli_env_strips_runner_credentials_but_preserves_cursor_auth(
    cursor_home: Path, monkeypatch: pytest.MonkeyPatch, explicit_env: bool
) -> None:
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

    overrides = {
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "private-runner-binding",
        "HOME": str(cursor_home.parent),
        "CURSOR_API_KEY": "cursor-test-credential",
        "CURSOR_DATA_DIR": str(cursor_home.parent / "data"),
    }
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)
    env = config.prepare_cursor_config_env("session", env=overrides if explicit_env else None)
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert env["CURSOR_API_KEY"] == "cursor-test-credential"
    assert env["HOME"] == str(cursor_home.parent)
    assert env["CURSOR_DATA_DIR"] == str(cursor_home.parent / "data")
