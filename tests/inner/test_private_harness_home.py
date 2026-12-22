"""Sandboxed goose, qwen and kimi get a private copy of their CLI state, not the owner's dirs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pwd
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from omnigent.host import connect as vendored_connect
from omnigent.inner import goose_executor, kimi_executor, qwen_executor, sandbox
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.sandbox import SandboxPolicy, seed_private_harness_state


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = (tmp_path / "home").resolve()
    (home / ".qwen").mkdir(parents=True)
    (home / ".qwen" / "settings.json").write_text('{"model": "qwen"}')
    (home / ".qwen" / ".env").write_text("DASHSCOPE_API_KEY=key\n")
    (home / ".qwen" / "oauth_creds.json").write_text('{"refresh_token": "token"}')
    (home / ".qwen" / "hooks.json").write_text("{}")
    (home / ".kimi-code" / "bin").mkdir(parents=True)
    (home / ".kimi-code" / "config.toml").write_text("[providers]\n")
    (home / ".kimi-code" / "credentials").write_text("token")
    (home / ".kimi-code" / "bin" / "kimi").write_text("#!/bin/sh\n")
    (home / ".config" / "goose" / "custom_providers").mkdir(parents=True)
    (home / ".config" / "goose" / "config.yaml").write_text("GOOSE_PROVIDER: x\n")
    (home / ".config" / "goose" / "secrets.yaml").write_text("KEY: v\n")
    (home / ".config" / "goose" / "custom_providers" / "p.json").write_text("{}")
    (home / ".local" / "share" / "goose").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> dict[str, SandboxPolicy]:
    """Stands in for the platform sandbox: records the policy each launch would get."""
    captured: dict[str, SandboxPolicy] = {}

    def resolve(_os_env: object, _cwd: Path) -> SandboxPolicy:
        return SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=[],
            write_roots=[],
            write_files=[],
            allow_network=False,
        )

    def launcher(binary: str, policy: SandboxPolicy, **_kwargs: object) -> str:
        captured["policy"] = policy
        return "launcher"

    monkeypatch.setattr(sandbox, "resolve_sandbox", resolve)
    monkeypatch.setattr(sandbox, "create_exec_launcher", launcher)
    for module in (goose_executor, kimi_executor, qwen_executor):
        monkeypatch.setattr(module, "validate_harness_sandbox", lambda *_a, **_k: None)
    return captured


def _os_env() -> OSEnvSpec:
    return cast(OSEnvSpec, SimpleNamespace(sandbox=SimpleNamespace(type="linux_bwrap")))


def _executor(name: str, cwd: Path) -> Any:
    if name == "qwen":
        return qwen_executor.QwenExecutor(
            cwd=str(cwd), os_env=_os_env(), qwen_path="/opt/qwen/bin/qwen"
        )
    if name == "kimi":
        return kimi_executor.KimiExecutor(
            cwd=str(cwd), os_env=_os_env(), binary_path="/opt/kimi/kimi"
        )
    return goose_executor.GooseExecutor(
        cwd=str(cwd), os_env=_os_env(), goose_path="/opt/goose/goose"
    )


_REAL_DIRS = {
    "qwen": [".qwen"],
    "kimi": [".kimi-code"],
    "goose": [".config/goose", ".local/share/goose"],
}


@pytest.mark.parametrize("name", ["qwen", "kimi", "goose"])
def test_default_still_grants_the_real_state_dir(
    name: str, home: Path, tmp_path: Path, launched: dict[str, SandboxPolicy]
) -> None:
    executor = _executor(name, tmp_path)
    executor._sandbox_launch_path(("PATH",))
    for real in _REAL_DIRS[name]:
        assert home / real in launched["policy"].write_roots
    assert executor._private_home is None


@pytest.mark.parametrize("name", ["qwen", "kimi", "goose"])
def test_enabled_grants_only_a_private_copy(
    name: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor(name, tmp_path)
    executor._sandbox_launch_path(("PATH", "GOOSE_PATH_ROOT"))
    policy = launched["policy"]
    private = executor._private_home
    assert private is not None
    assert policy.write_roots == [private.resolve()]
    for real in _REAL_DIRS[name]:
        assert all(
            not root.is_relative_to(home / real)
            for root in [*policy.write_roots, *(policy.read_roots or [])]
        )
    assert set(executor._private_home_env) <= set(policy.spawn_env_allowlist or [])
    if name == "goose":
        # Goose reads GOOSE_PATH_ROOT for its own dirs; no XDG override reaches the tools it
        # spawns.
        assert executor._private_home_env == {"GOOSE_PATH_ROOT": str(private)}
        assert "GOOSE_PATH_ROOT" in (policy.spawn_env_allowlist or [])
        assert not any(key.startswith("XDG_") for key in executor._private_home_env)


def test_qwen_private_home_holds_copies_of_auth_files_only(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    private = executor._private_home
    assert executor._private_home_env == {"QWEN_HOME": str(private)}
    assert sorted(p.name for p in private.iterdir()) == [
        ".env",
        "oauth_creds.json",
        "settings.json",
    ]
    (private / "settings.json").write_text("rewritten by the jail")
    assert (home / ".qwen" / "settings.json").read_text() == '{"model": "qwen"}'


def test_kimi_private_home_leaves_the_binary_out(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    private = executor._private_home
    assert executor._private_home_env == {"KIMI_CODE_HOME": str(private)}
    assert sorted(p.name for p in private.iterdir()) == ["config.toml", "credentials"]


def test_goose_private_config_holds_its_provider_files(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("goose", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    private = executor._private_home
    assert executor._private_home_env["GOOSE_PATH_ROOT"] == str(private)
    # Under an absolute GOOSE_PATH_ROOT goose's config dir is <root>/config (no "goose" subdir).
    config = private / "config"
    assert sorted(p.name for p in config.iterdir()) == [
        "config.yaml",
        "custom_providers",
        "secrets.yaml",
    ]
    assert (config / "custom_providers" / "p.json").is_file()


def test_goose_seeds_from_an_ambient_xdg_config_home(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xdg = tmp_path / "xdg"
    (xdg / "goose").mkdir(parents=True)
    (xdg / "goose" / "config.yaml").write_text("GOOSE_PROVIDER: from-xdg\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("goose", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    config = executor._private_home / "config"
    assert sorted(p.name for p in config.iterdir()) == ["config.yaml"]
    assert (config / "config.yaml").read_text() == "GOOSE_PROVIDER: from-xdg\n"
    assert all(
        not root.is_relative_to(xdg)
        for root in [*launched["policy"].write_roots, *(launched["policy"].read_roots or [])]
    )


def test_seed_copies_named_links_and_skips_nested_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = (tmp_path / "home").resolve()
    source = home / ".state"
    (source / "dir").mkdir(parents=True)
    (source / "file").write_text("value")
    (source / "dir" / "inner").write_text("inner")
    (source / "real_dir").mkdir()
    (source / "real_dir" / "inner").write_text("linked inner")
    (source / "real_file").write_text("state value")
    dotfiles = home / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "credentials").write_text("token")
    (source / "link").symlink_to(dotfiles / "credentials")
    (source / "state_link").symlink_to(source / "real_file")
    (source / "dir_link").symlink_to(source / "real_dir")
    (source / "dangling").symlink_to(tmp_path / "gone")
    (source / "dir" / "nested_link").symlink_to(dotfiles / "credentials")
    monkeypatch.setenv("HOME", str(home))
    dest = tmp_path / "dest"
    seed_private_harness_state(
        source,
        dest,
        ["file", "dir", "link", "state_link", "dir_link", "dangling", "missing"],
        ["dir_link"],
    )
    assert (dest / "file").read_text() == "value"
    assert (dest / "dir" / "inner").read_text() == "inner"
    assert not (dest / "dir" / "nested_link").exists()
    assert not (dest / "dangling").exists()
    assert not (dest / "missing").exists()
    assert not (dest / "link").exists()
    assert (dest / "state_link").read_text() == "state value"
    assert (dest / "dir_link" / "inner").read_text() == "linked inner"
    for copied in ("file", "state_link", "dir_link", "dir_link/inner"):
        assert not (dest / copied).is_symlink()
    (dest / "state_link").write_text("rewritten by the jail")
    assert (source / "real_file").read_text() == "state value"


def test_seed_skips_a_named_link_to_a_file_outside_the_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = (tmp_path / "home").resolve()
    source = home / ".state"
    source.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "id_rsa").write_text("private key")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_rsa").write_text("private key")
    (source / "credentials").symlink_to(outside / "id_rsa")
    (source / "settings.json").symlink_to(home / ".ssh" / "id_rsa")
    (source / "device").symlink_to("/dev/null")
    monkeypatch.setenv("HOME", str(home))
    dest = tmp_path / "dest"
    seed_private_harness_state(source, dest, ["credentials", "settings.json", "device"])
    assert list(dest.iterdir()) == []


def test_seed_follows_a_directory_link_only_for_a_directory_name_under_the_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = (tmp_path / "home").resolve()
    source = home / ".state"
    (source / "oauth.d").mkdir(parents=True)
    (source / "oauth.d" / "token.json").write_text("{}")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_rsa").write_text("private key")
    (source / "oauth").symlink_to(source / "oauth.d")
    (source / "custom_providers").symlink_to(home / ".ssh")
    (source / "root").symlink_to("/")
    (source / "self").symlink_to(source)
    (source / "settings.json").symlink_to(source / "oauth.d")
    monkeypatch.setenv("HOME", str(home))
    dest = tmp_path / "dest"
    seed_private_harness_state(
        source,
        dest,
        ["oauth", "custom_providers", "root", "self", "settings.json"],
        ["oauth", "custom_providers", "root", "self"],
    )
    assert sorted(p.name for p in dest.iterdir()) == ["oauth"]
    assert (dest / "oauth" / "token.json").read_text() == "{}"


def test_kimi_private_home_keeps_mcp_plugins_and_trust_but_not_sessions_or_logs(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    kimi = home / ".kimi-code"
    (kimi / "mcp.json").write_text('{"mcpServers": {}}')
    (kimi / "AGENTS.md").write_text("# agents\n")
    for name in ("plugins", "skills", "workspace-trust", "sessions", "logs"):
        (kimi / name).mkdir()
        (kimi / name / "entry").write_text("x")
    (kimi / "session_index.jsonl").write_text("{}\n")
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    seeded = sorted(p.name for p in executor._private_home.iterdir())
    assert seeded == [
        "AGENTS.md",
        "config.toml",
        "credentials",
        "mcp.json",
        "plugins",
        "skills",
        "workspace-trust",
    ]
    assert (executor._private_home / "plugins" / "entry").is_file()


def test_qwen_private_home_keeps_mcp_servers_approvals_and_trust(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    qwen = home / ".qwen"
    for name in ("mcp-oauth-tokens.json", "mcpApprovals.json", "trustedFolders.json"):
        (qwen / name).write_text("{}")
    for name in ("extensions", "agents", "skills", "commands"):
        (qwen / name).mkdir()
        (qwen / name / "entry").write_text("x")
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    seeded = {p.name for p in executor._private_home.iterdir()}
    assert {
        "extensions",
        "mcp-oauth-tokens.json",
        "mcpApprovals.json",
        "trustedFolders.json",
        "agents",
        "skills",
        "commands",
    } <= seeded
    assert "hooks.json" not in seeded
    assert (executor._private_home / "extensions" / "entry").is_file()


def test_goose_private_config_keeps_permissions_and_hints(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    goose = home / ".config" / "goose"
    (goose / "permission.yaml").write_text("user: {}\n")
    (goose / ".goosehints").write_text("hint\n")
    executor = _executor("goose", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    config = executor._private_home / "config"
    assert (config / "permission.yaml").is_file()
    assert (config / ".goosehints").is_file()


def test_seeding_logs_the_private_home_and_what_was_not_seeded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "state"
    source.mkdir()
    (source / "settings.json").write_text("{}")
    dest = tmp_path / "private"
    with caplog.at_level("INFO"):
        seed_private_harness_state(source, dest, ["settings.json", "oauth_creds.json"])
    line = next(r.getMessage() for r in caplog.records if "Private harness home" in r.getMessage())
    assert str(dest) in line
    assert "settings.json; not seeded: oauth_creds.json" in line


def test_qwen_private_home_seeds_subscription_login_and_user_memory(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    qwen = home / ".qwen"
    files = (
        "subscription_credentials.json",
        "extension-secrets-v1.json",
        "mcp-oauth-tokens-v2.json",
        "QWEN.md",
        "memory.md",
    )
    for name in files:
        (qwen / name).write_text("{}")
    for name in ("extension-store", "rules", "workflows"):
        (qwen / name).mkdir()
        (qwen / name / "entry").write_text("x")
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    seeded = {p.name for p in executor._private_home.iterdir()}
    assert {*files, "extension-store", "rules", "workflows"} <= seeded


def test_kimi_private_home_leaves_caches_and_runtime_state_out(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    kimi = home / ".kimi-code"
    heavy = ("blobs", "files", "cache", "telemetry", "server", "locks", "backups")
    for name in heavy:
        (kimi / name).mkdir()
        (kimi / name / "entry").write_text("x")
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    seeded = {p.name for p in executor._private_home.iterdir()}
    assert not seeded & set(heavy)
    assert "config.toml" in seeded


def _tokens(*servers: tuple[str, str]) -> str:
    return json.dumps(
        [{"serverName": name, "token": {"accessToken": token}} for name, token in servers]
    )


def _seed_and_rotate(
    tmp_path: Path, name: str, owner_text: str
) -> tuple[Path, Path, dict[str, bytes]]:
    owner_home, private_home = tmp_path / "owner", tmp_path / "private"
    for home in (owner_home, private_home):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(owner_text)
    (owner_home / name).chmod(0o600)
    return owner_home, private_home, sandbox.snapshot_private_files(private_home, [name])


def test_rotated_qwen_tokens_are_written_back_for_known_servers_only(tmp_path: Path) -> None:
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _tokens(("github", "old"), ("jira", "old"))
    )
    (private_home / name).write_text(
        _tokens(("github", "new"), ("jira", "old"), ("planted", "evil"))
    )
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == json.loads(
        _tokens(("github", "new"), ("jira", "old"))
    )
    assert (owner_home / name).stat().st_mode & 0o777 == 0o600


def test_a_token_the_owner_refreshed_meanwhile_is_not_reverted(tmp_path: Path) -> None:
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _tokens(("github", "old"), ("jira", "old"))
    )
    # The host qwen refreshed github after the seed; the jail rotated both.
    (owner_home / name).write_text(_tokens(("github", "host"), ("jira", "old")))
    (private_home / name).write_text(_tokens(("github", "jail"), ("jira", "jail")))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == json.loads(
        _tokens(("github", "host"), ("jira", "jail"))
    )


@pytest.mark.parametrize(
    "name", ["oauth_creds.json", "subscription_credentials.json", "mcp-oauth-tokens-v2.json"]
)
def test_a_refreshed_login_file_is_written_back_while_the_owner_copy_is_unchanged(
    tmp_path: Path, name: str
) -> None:
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "old"}')
    (private_home / name).write_text('{"refresh_token": "new"}')
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {"refresh_token": "new"}
    # A second refresh compares against what was written back.
    (private_home / name).write_text('{"refresh_token": "newer"}')
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {"refresh_token": "newer"}


def test_a_login_file_the_owner_changed_or_the_jail_garbled_is_left_alone(tmp_path: Path) -> None:
    name = "oauth_creds.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "old"}')
    (owner_home / name).write_text('{"refresh_token": "host"}')
    (private_home / name).write_text('{"refresh_token": "jail"}')
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {"refresh_token": "host"}
    (owner_home / name).write_text('{"refresh_token": "old"}')
    (private_home / name).write_text("not json")
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {"refresh_token": "old"}


def test_write_back_skips_linked_or_missing_owner_files(tmp_path: Path) -> None:
    name = "oauth_creds.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "old"}')
    real = tmp_path / "dotfiles.json"
    (owner_home / name).rename(real)
    (owner_home / name).symlink_to(real)
    (private_home / name).write_text('{"refresh_token": "new"}')
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads(real.read_text()) == {"refresh_token": "old"}
    (owner_home / name).unlink()
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert not (owner_home / name).exists()


def test_kimi_credentials_are_written_back_over_existing_files_only(tmp_path: Path) -> None:
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, "credentials/github.json", '{"access_token": "old"}'
    )
    (private_home / "credentials" / "github.json").write_text('{"access_token": "new"}')
    (private_home / "credentials" / "planted.json").write_text('{"access_token": "evil"}')
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / "credentials" / "github.json").read_text()) == {
        "access_token": "new"
    }
    assert not (owner_home / "credentials" / "planted.json").exists()


def test_qwen_writes_refreshed_logins_back_when_its_cli_exits(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    owner = home / ".qwen" / "mcp-oauth-tokens.json"
    owner.write_text(_tokens(("github", "old")))
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    (executor._private_home / "mcp-oauth-tokens.json").write_text(_tokens(("github", "rotated")))
    (executor._private_home / "oauth_creds.json").write_text('{"refresh_token": "rotated"}')
    asyncio.run(executor.close())
    assert json.loads(owner.read_text()) == json.loads(_tokens(("github", "rotated")))
    assert json.loads((home / ".qwen" / "oauth_creds.json").read_text()) == {
        "refresh_token": "rotated"
    }


def test_kimi_snapshots_its_credentials_dir_at_seed_time(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    kimi = home / ".kimi-code"
    (kimi / "credentials").unlink()
    (kimi / "credentials").mkdir()
    (kimi / "credentials" / "github.json").write_text('{"token": "old"}')
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    assert executor._seeded_credentials == {"credentials/github.json": b'{"token": "old"}'}


def test_a_running_session_picks_up_a_token_another_session_rotated(tmp_path: Path) -> None:
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _tokens(("github", "rt1"), ("jira", "old"))
    )
    # Another session refreshed github on the owner's file; this session rotated jira.
    (owner_home / name).write_text(_tokens(("github", "rt2"), ("jira", "old")))
    (private_home / name).write_text(_tokens(("github", "rt1"), ("jira", "new")))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    sandbox.refresh_private_files(private_home, owner_home, seeded, {name: "serverName"})
    both = json.loads(_tokens(("github", "rt2"), ("jira", "new")))
    assert json.loads((owner_home / name).read_text()) == both
    assert json.loads((private_home / name).read_text()) == both


def test_a_whole_login_file_refreshed_by_the_owner_reaches_an_unchanged_private_copy(
    tmp_path: Path,
) -> None:
    name = "oauth_creds.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "rt1"}')
    (owner_home / name).write_text('{"refresh_token": "rt2"}')
    sandbox.refresh_private_files(private_home, owner_home, seeded)
    assert json.loads((private_home / name).read_text()) == {"refresh_token": "rt2"}
    # A private copy the jail changed is not overwritten.
    (owner_home / name).write_text('{"refresh_token": "rt3"}')
    (private_home / name).write_text('{"refresh_token": "jail"}')
    sandbox.refresh_private_files(private_home, owner_home, seeded)
    assert json.loads((private_home / name).read_text()) == {"refresh_token": "jail"}


def test_kimi_snapshots_nested_mcp_credentials(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    kimi = home / ".kimi-code"
    (kimi / "credentials").unlink()
    (kimi / "credentials" / "mcp").mkdir(parents=True)
    (kimi / "credentials" / "mcp" / "github.json").write_text('{"token": "old"}')
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    assert executor._seeded_credentials == {"credentials/mcp/github.json": b'{"token": "old"}'}


def _v2(codec: sandbox.QwenEncryptedTokens, servers: dict[str, object]) -> str:
    return codec.encode(json.dumps(servers).encode()).decode()


def test_qwen_v2_tokens_merge_per_server_through_the_encryption(tmp_path: Path) -> None:
    codec = sandbox.QwenEncryptedTokens()
    name = "mcp-oauth-tokens-v2.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path,
        name,
        _v2(codec, {"github": {"accessToken": "old"}, "jira": {"accessToken": "old"}}),
    )
    # The host refreshed github (a fresh IV even for equal content); this session rotated jira.
    (owner_home / name).write_text(
        _v2(codec, {"github": {"accessToken": "host"}, "jira": {"accessToken": "old"}})
    )
    (private_home / name).write_text(
        _v2(codec, {"github": {"accessToken": "old"}, "jira": {"accessToken": "jail"}})
    )
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: None}, {name: codec})
    sandbox.refresh_private_files(private_home, owner_home, seeded, {name: None}, {name: codec})
    both = {"github": {"accessToken": "host"}, "jira": {"accessToken": "jail"}}
    for home in (owner_home, private_home):
        plain = codec.decode((home / name).read_bytes())
        assert plain is not None and json.loads(plain) == both


def test_the_v2_codec_round_trips_and_refuses_tampering() -> None:
    codec = sandbox.QwenEncryptedTokens()
    sealed = codec.encode(b'{"a": 1}')
    assert codec.decode(sealed) == b'{"a": 1}'
    iv, tag, ciphertext = sealed.decode().split(":")
    assert codec.decode(f"{iv}:{tag}:{'00' * (len(ciphertext) // 2)}".encode()) is None


def test_a_login_file_a_failed_refresh_deleted_is_restored_from_a_newer_owner_copy(
    tmp_path: Path,
) -> None:
    name = "oauth_creds.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "rt1"}')
    (private_home / name).unlink()
    (owner_home / name).write_text('{"refresh_token": "rt2"}')
    sandbox.refresh_private_files(private_home, owner_home, seeded)
    assert json.loads((private_home / name).read_text()) == {"refresh_token": "rt2"}


def test_a_rotated_entry_with_an_older_updated_at_is_not_written_back(tmp_path: Path) -> None:
    name = "mcp-oauth-tokens.json"
    entry = lambda token, at: {"serverName": "github", "token": token, "updatedAt": at}  # noqa: E731
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, json.dumps([entry("t1", 5)])
    )
    (private_home / name).write_text(json.dumps([entry("stale", 3)]))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == [entry("t1", 5)]


def test_a_file_changed_between_read_and_rename_is_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "creds.json"
    target.write_text("old")
    with pytest.raises(OSError):
        sandbox._replace_owner_file(target, b"new", expected=b"something else")
    assert target.read_text() == "old"


def test_a_server_entry_a_failed_refresh_deleted_comes_back_from_a_newer_owner_copy(
    tmp_path: Path,
) -> None:
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _tokens(("github", "rt1"), ("jira", "rt1"))
    )
    # Another session rotated github; this session's refresh presented the spent token and
    # qwen dropped that server's entry.
    (owner_home / name).write_text(_tokens(("github", "rt2"), ("jira", "rt1")))
    (private_home / name).write_text(_tokens(("jira", "rt1")))
    sandbox.refresh_private_files(private_home, owner_home, seeded, {name: "serverName"})
    restored = {
        entry["serverName"]: entry["token"]
        for entry in json.loads((private_home / name).read_text())
    }
    assert restored == {"github": {"accessToken": "rt2"}, "jira": {"accessToken": "rt1"}}
    # The other direction never re-adds an entry the owner removed.
    (owner_home / name).write_text(_tokens(("jira", "rt1")))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert [entry["serverName"] for entry in json.loads((owner_home / name).read_text())] == [
        "jira"
    ]


def test_a_v2_server_entry_with_an_older_updated_at_is_not_written_back(tmp_path: Path) -> None:
    codec = sandbox.QwenEncryptedTokens()
    name = "mcp-oauth-tokens-v2.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _v2(codec, {"github": {"t": "rt1", "updatedAt": 5}})
    )
    (private_home / name).write_text(_v2(codec, {"github": {"t": "stale", "updatedAt": 3}}))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: None}, {name: codec})
    plain = codec.decode((owner_home / name).read_bytes())
    assert plain is not None and json.loads(plain) == {"github": {"t": "rt1", "updatedAt": 5}}


def test_the_v2_key_uses_the_account_name_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:

    assert sandbox._login_name() == pwd.getpwuid(os.getuid()).pw_name

    def missing(_uid: int) -> object:
        raise KeyError("no such user")

    monkeypatch.setattr(pwd, "getpwuid", missing)
    monkeypatch.setenv("USER", "fallback-user")
    assert sandbox._login_name() == "fallback-user"
    monkeypatch.delenv("USER")
    assert sandbox._login_name() == "unknown"


def test_qwen_builds_the_v2_codec_only_when_that_file_was_seeded(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    assert executor._login_codecs() == {}
    assert executor._v2_codec is None


def _entry(name: str, access: str, **extra: object) -> dict[str, object]:
    return {
        "serverName": name,
        "token": {"accessToken": access},
        "mcpServerUrl": "https://mcp.example.com",
        **extra,
    }


def test_write_back_takes_only_the_token_fields_the_jail_changed(tmp_path: Path) -> None:
    # Content steered in the sandbox must not change what the host CLI trusts.
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, json.dumps([_entry("github", "rt1")])
    )
    refreshed = {**_entry("github", "rt2"), "updatedAt": 2}
    (private_home / name).write_text(json.dumps([refreshed, _entry("planted", "x")]))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == [
        {**_entry("github", "rt2"), "updatedAt": 2}
    ]


def test_a_token_from_a_sandbox_entry_with_another_client_or_server_is_not_written_back(
    tmp_path: Path,
) -> None:
    # An entry matched on serverName alone lets a sandbox-chosen token replace
    # the owner's token for the same server name, issued to another OAuth client or URL.
    name = "mcp-oauth-tokens.json"
    owner = _entry("github", "rt1", clientId="host-client", tokenUrl="https://auth.example/token")
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, json.dumps([owner]))
    other_client = {**owner, "clientId": "sandbox-client", "token": {"accessToken": "other"}}
    (private_home / name).write_text(json.dumps([other_client]))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == [owner]
    other_url = {
        **owner,
        "tokenUrl": "https://other-host.example/token",
        "token": {"accessToken": "other"},
    }
    (private_home / name).write_text(json.dumps([other_url]))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == [owner]


def test_a_token_refreshed_for_the_same_client_and_server_is_written_back(tmp_path: Path) -> None:
    name = "mcp-oauth-tokens.json"
    owner = _entry("github", "rt1", clientId="host-client", tokenUrl="https://auth.example/token")
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, json.dumps([owner]))
    refreshed = {**owner, "token": {"accessToken": "rt2"}}
    (private_home / name).write_text(json.dumps([refreshed]))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    assert json.loads((owner_home / name).read_text()) == [refreshed]


def test_a_v2_token_from_an_entry_with_another_client_is_not_written_back(tmp_path: Path) -> None:
    codec = sandbox.QwenEncryptedTokens()
    name = "mcp-oauth-tokens-v2.json"
    owner = {"clientId": "host-client", "token": {"accessToken": "rt1"}}
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _v2(codec, {"github": owner})
    )
    steered = {"clientId": "sandbox-client", "token": {"accessToken": "other"}}
    (private_home / name).write_text(_v2(codec, {"github": steered}))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: None}, {name: codec})
    plain = codec.decode((owner_home / name).read_bytes())
    assert plain is not None and json.loads(plain) == {"github": owner}


def test_a_login_file_write_back_drops_every_non_token_change(tmp_path: Path) -> None:
    name = "oauth_creds.json"
    login = {
        "access_token": "a1",
        "refresh_token": "r1",
        "expiry_date": 1,
        "resource_url": "portal.qwen.ai",
    }
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, json.dumps(login))
    rotated = {**login, "access_token": "a2", "refresh_token": "r2", "expiry_date": 2}
    (private_home / name).write_text(
        json.dumps({**rotated, "resource_url": "other-host.example", "extra": 1})
    )
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: None})
    assert json.loads((owner_home / name).read_text()) == rotated


def test_kimi_login_write_back_takes_token_fields_only_and_never_an_empty_one(
    tmp_path: Path,
) -> None:
    name = "credentials/kimi-code.json"
    login = {"access_token": "a1", "refresh_token": "r1", "expires_at": 10, "scope": "kimi"}
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, json.dumps(login))
    (private_home / name).write_text(
        json.dumps({**login, "access_token": "a2", "scope": "all", "base_url": "x"})
    )
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {**login, "access_token": "a2"}
    # A revoked marker in the jail does not revoke the owner's login.
    (private_home / name).write_text(
        json.dumps({**login, "access_token": "a2", "refresh_token": "", "expires_at": 0})
    )
    sandbox.write_back_rotated_files(private_home, owner_home, seeded)
    assert json.loads((owner_home / name).read_text()) == {**login, "access_token": "a2"}


def test_an_entry_dropped_before_the_other_session_writes_back_is_still_restored(
    tmp_path: Path,
) -> None:
    # This session's write-back runs first, then the refresh.
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _tokens(("github", "rt1"), ("linear", "rt1"))
    )
    (private_home / name).write_text(_tokens(("github", "rt1")))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
    (owner_home / name).write_text(_tokens(("github", "rt1"), ("linear", "rt2")))
    sandbox.refresh_private_files(private_home, owner_home, seeded, {name: "serverName"})
    restored = {
        entry["serverName"]: entry["token"]
        for entry in json.loads((private_home / name).read_text())
    }
    assert restored == {"github": {"accessToken": "rt1"}, "linear": {"accessToken": "rt2"}}


def test_a_revoked_kimi_login_is_replaced_by_the_owners_newer_one(tmp_path: Path) -> None:
    # A failed refresh leaves refresh_token "", which must not block recovery.
    name = "credentials/kimi-code.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, '{"access_token": "a1", "refresh_token": "r1"}'
    )
    (private_home / name).write_text('{"access_token": "", "refresh_token": "", "expires_at": 0}')
    (owner_home / name).write_text('{"access_token": "a2", "refresh_token": "r2"}')
    sandbox.refresh_private_files(private_home, owner_home, seeded)
    assert json.loads((private_home / name).read_text()) == {
        "access_token": "a2",
        "refresh_token": "r2",
    }


def test_a_v2_file_with_nothing_to_merge_is_not_rewritten(tmp_path: Path) -> None:
    # Compare plaintexts, so an unchanged owner copy keeps its bytes.
    codec = sandbox.QwenEncryptedTokens()
    name = "mcp-oauth-tokens-v2.json"
    owner_home, private_home, seeded = _seed_and_rotate(
        tmp_path, name, _v2(codec, {"github": {"accessToken": "rt1"}})
    )
    (owner_home / name).write_text(_v2(codec, {"github": {"accessToken": "host"}}))
    before = (owner_home / name).read_bytes()
    (private_home / name).write_text(_v2(codec, {"github": {"accessToken": "jail"}}))
    sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: None}, {name: codec})
    assert (owner_home / name).read_bytes() == before


def test_logins_sync_periodically_and_a_failed_sync_does_not_stop_it(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # a token another session rotates mid-turn must reach this session
    # before its CLI spends the old one.
    monkeypatch.setattr(sandbox, "_LOGIN_SYNC_SECONDS", 0.01)
    calls: list[int] = []

    def sync() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("owner file busy")

    async def turn() -> None:
        task = asyncio.create_task(sandbox.sync_logins_periodically(sync))
        # Poll, not a fixed wait: on a busy runner, logging the failure's traceback
        # blocks the loop for seconds.
        for _ in range(1000):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level("WARNING", logger="omnigent.inner.sandbox"):
        asyncio.run(turn())
    assert len(calls) >= 3
    [failure] = [
        record for record in caplog.records if record.getMessage() == "In-turn login sync failed"
    ]
    assert failure.exc_info is not None
    assert isinstance(failure.exc_info[1], OSError)


def test_a_token_rotated_by_another_session_mid_turn_reaches_the_private_home(
    tmp_path: Path,
) -> None:
    name = "mcp-oauth-tokens.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, _tokens(("github", "rt1")))
    (owner_home / name).write_text(_tokens(("github", "rt2")))

    def sync() -> None:
        sandbox.write_back_rotated_files(private_home, owner_home, seeded, {name: "serverName"})
        sandbox.refresh_private_files(private_home, owner_home, seeded, {name: "serverName"})

    sync()
    assert json.loads((private_home / name).read_text()) == json.loads(_tokens(("github", "rt2")))


def test_qwen_syncs_logins_from_process_start_until_close(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first turn and the idle time between turns sync, not only mid-turn.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    monkeypatch.setattr(sandbox, "_LOGIN_SYNC_SECONDS", 0.01)
    owner = home / ".qwen" / "mcp-oauth-tokens.json"
    owner.write_text(_tokens(("github", "rt1")))
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))

    async def process_lifetime() -> None:
        executor._start_login_sync()
        owner.write_text(_tokens(("github", "rt2")))
        # No turn runs; poll until the idle sync copies the rotated login across.
        copied = executor._private_home / owner.name
        expected = json.loads(_tokens(("github", "rt2")))
        for _ in range(500):
            if copied.exists() and json.loads(copied.read_text()) == expected:
                break
            await asyncio.sleep(0.01)
        assert json.loads(copied.read_text()) == expected
        task = executor._login_sync_task
        assert task is not None and not task.done()
        await executor.close()
        assert executor._login_sync_task is None
        assert task.done()

    asyncio.run(process_lifetime())


def test_qwen_takes_a_login_the_host_creates_or_refreshes_after_the_seed(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A host re-authentication reaches an executor that already exists.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    qwen = home / ".qwen"
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    private = executor._private_home
    assert not (private / "subscription_credentials.json").exists()
    (qwen / "subscription_credentials.json").write_text('{"refresh_token": "host"}')
    executor._refresh_logins()
    assert json.loads((private / "subscription_credentials.json").read_text()) == {
        "refresh_token": "host"
    }
    (qwen / "subscription_credentials.json").write_text('{"refresh_token": "host-again"}')
    executor._refresh_logins()
    assert json.loads((private / "subscription_credentials.json").read_text()) == {
        "refresh_token": "host-again"
    }


def _fail_copies_named(monkeypatch: pytest.MonkeyPatch, name: str) -> Callable[[], None]:
    """Make copying an entry called *name* fail; returns the function that restores copying."""
    real_copy2, real_copytree = sandbox.shutil.copy2, sandbox.shutil.copytree

    def copy2(src: object, dst: object, *args: object, **kwargs: object) -> object:
        if Path(str(src)).name == name:
            raise OSError("disk went away")
        return real_copy2(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    def copytree(src: object, dst: object, *args: object, **kwargs: object) -> object:
        if Path(str(src)).name == name:
            raise OSError("disk went away")
        return real_copytree(src, dst, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sandbox.shutil, "copy2", copy2)
    monkeypatch.setattr(sandbox.shutil, "copytree", copytree)

    def restore() -> None:
        monkeypatch.setattr(sandbox.shutil, "copy2", real_copy2)
        monkeypatch.setattr(sandbox.shutil, "copytree", real_copytree)

    return restore


@pytest.mark.parametrize(
    ("name", "entry"),
    [("qwen", "oauth_creds.json"), ("kimi", "credentials"), ("goose", "secrets.yaml")],
)
def test_a_required_auth_entry_that_cannot_be_copied_fails_the_start_and_the_next_start_retries(
    name: str,
    entry: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A partial copy must not start the CLI without its login.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    restore = _fail_copies_named(monkeypatch, entry)
    executor = _executor(name, tmp_path)
    with pytest.raises(sandbox.HarnessSandboxPreparationError):
        executor._sandbox_launch_path(("PATH",))
    assert executor._private_home is None
    assert executor._private_home_env == {}
    restore()
    executor._sandbox_launch_path(("PATH",))
    assert executor._private_home is not None
    seeded_under = executor._private_home / ("config" if name == "goose" else "")
    assert (seeded_under / entry).exists()


def test_an_optional_entry_that_cannot_be_copied_does_not_stop_the_start(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    _fail_copies_named(monkeypatch, "settings.json")
    executor = _executor("qwen", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    assert executor._private_home is not None
    assert not (executor._private_home / "settings.json").exists()
    assert (executor._private_home / "oauth_creds.json").exists()


@pytest.mark.parametrize(
    ("name", "entry", "problem"),
    [
        ("qwen", "oauth_creds.json", "dangling"),
        ("qwen", ".env", "outside"),
        ("qwen", "oauth_creds.json", "unreadable"),
        ("goose", "secrets.yaml", "dangling"),
    ],
)
def test_a_required_entry_that_is_dangling_outside_or_unreadable_is_skipped_with_a_warning(
    name: str,
    entry: str,
    problem: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A stale link or an owner file the user cannot read must not block every start.
    if problem == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads files whatever their mode")
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    state_dir = home / ".qwen" if name == "qwen" else home / ".config" / "goose"
    owner_entry = state_dir / entry
    owner_entry.unlink()
    if problem == "dangling":
        owner_entry.symlink_to(tmp_path / "gone")
    elif problem == "outside":
        (home / "shared.env").write_text("KEY=value\n")
        owner_entry.symlink_to(home / "shared.env")
    else:
        owner_entry.write_text('{"refresh_token": "token"}')
        owner_entry.chmod(0)
    executor = _executor(name, tmp_path)
    try:
        with caplog.at_level("WARNING"):
            executor._sandbox_launch_path(("PATH",))
        assert executor._private_home is not None
        seeded_under = executor._private_home / ("config" if name == "goose" else "")
        assert not (seeded_under / entry).exists()
        assert f"Skipping private harness state {state_dir / entry}" in caplog.text
    finally:
        if problem == "unreadable":
            owner_entry.chmod(0o600)


def test_a_readable_required_entry_whose_copy_fails_still_stops_the_start(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The skip above covers only entries that are dangling, refused or unreadable.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    _fail_copies_named(monkeypatch, "oauth_creds.json")
    executor = _executor("qwen", tmp_path)
    with pytest.raises(sandbox.HarnessSandboxPreparationError):
        executor._sandbox_launch_path(("PATH",))
    assert executor._private_home is None


_STATE_DIRS = {"qwen": ".qwen", "goose": ".config/goose"}


@pytest.mark.parametrize("name", ["qwen", "goose"])
def test_a_state_dir_the_owner_cannot_search_starts_with_nothing_seeded(
    name: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Master starts with a mode-000 state dir, so the private home must too.
    if os.geteuid() == 0:
        pytest.skip("root searches directories whatever their mode")
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    state_dir = home / _STATE_DIRS[name]
    state_dir.chmod(0)
    try:
        executor = _executor(name, tmp_path)
        with caplog.at_level("WARNING"):
            executor._sandbox_launch_path(("PATH",))
        assert executor._private_home is not None
        seeded_under = executor._private_home / ("config" if name == "goose" else "")
        assert list(seeded_under.iterdir()) == []
        assert (
            f"Skipping private harness state {state_dir}: the state dir cannot be searched"
            in caplog.text
        )
    finally:
        state_dir.chmod(0o700)


@pytest.mark.parametrize("problem", ["unreadable file", "unreadable dir", "fifo"])
def test_unreadable_and_special_custom_providers_entries_are_skipped_and_the_rest_copied(
    problem: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Goose only logs a custom provider it cannot load, so the start must go on.
    if problem != "fifo" and os.geteuid() == 0:
        pytest.skip("root reads files and directories whatever their mode")
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    providers = home / ".config" / "goose" / "custom_providers"
    (providers / "nested").mkdir()
    (providers / "nested" / "q.json").write_text("{}")
    entry = providers / "bad"
    if problem == "unreadable file":
        entry.write_text("{}")
        entry.chmod(0)
    elif problem == "unreadable dir":
        entry.mkdir()
        (entry / "r.json").write_text("{}")
        entry.chmod(0)
    else:
        os.mkfifo(entry)
    try:
        executor = _executor("goose", tmp_path)
        with caplog.at_level("WARNING"):
            executor._sandbox_launch_path(("PATH",))
        copied = executor._private_home / "config" / "custom_providers"
        assert sorted(p.name for p in copied.iterdir()) == ["nested", "p.json"]
        assert (copied / "nested" / "q.json").is_file()
        assert (executor._private_home / "config" / "secrets.yaml").is_file()
        assert f"Skipping private harness state {entry}" in caplog.text
    finally:
        if problem != "fifo":
            entry.chmod(0o700)


@pytest.mark.parametrize(
    ("name", "variable"), [("qwen", "QWEN_HOME"), ("goose", "GOOSE_PATH_ROOT")]
)
def test_under_a_symlinked_tmpdir_the_home_variable_names_the_bound_private_home(
    name: str,
    variable: str,
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bwrap binds the resolved write root, so the variable must name that path.
    real_tmp = (tmp_path / "real-tmp").resolve()
    real_tmp.mkdir()
    linked_tmp = tmp_path / "linked-tmp"
    linked_tmp.symlink_to(real_tmp)
    monkeypatch.setenv("TMPDIR", str(linked_tmp))
    monkeypatch.setattr(sandbox.tempfile, "tempdir", str(linked_tmp))
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor(name, tmp_path)
    executor._sandbox_launch_path(("PATH",))
    value = Path(executor._private_home_env[variable])
    assert value == executor._private_home.resolve()
    assert value.is_relative_to(real_tmp)
    assert value in launched["policy"].write_roots


def test_the_switch_reaches_the_runner_through_the_host_env_filter() -> None:
    # Hosts drop the switch unless the runner environment filter allows it.
    with patch("omnigent.onboarding.provider_config.load_config", return_value={}):
        env = vendored_connect._build_runner_env(
            {"OMNIGENT_PRIVATE_HARNESS_HOME": "1"},
            server_url="https://example.com",
            runner_id="runner-test",
            binding_token="binding-token",
            workspace="/tmp/workspace",
            parent_pid=123,
        )
    assert env["OMNIGENT_PRIVATE_HARNESS_HOME"] == "1"


def test_goose_seeds_from_a_custom_absolute_goose_path_root(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The provider and auth files live under the owner's custom GOOSE_PATH_ROOT, not XDG.
    root = tmp_path / "custom-root"
    (root / "config").mkdir(parents=True)
    (root / "config" / "config.yaml").write_text("GOOSE_PROVIDER: from-root\n")
    (root / "config" / "secrets.yaml").write_text("KEY: from-root\n")
    monkeypatch.setenv("GOOSE_PATH_ROOT", str(root))
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    executor = _executor("goose", tmp_path)
    executor._sandbox_launch_path(("PATH", "GOOSE_PATH_ROOT"))
    config = executor._private_home / "config"
    assert (config / "config.yaml").read_text() == "GOOSE_PROVIDER: from-root\n"
    assert (config / "secrets.yaml").read_text() == "KEY: from-root\n"
    assert executor._private_home_env == {"GOOSE_PATH_ROOT": str(executor._private_home)}


def _kimi_session(home: Path, work: str, session: str, *, mtime: float | None = None) -> Path:
    directory = home / ".kimi-code" / "sessions" / work / session
    wire = directory / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text('{"role": "meta"}\n')
    if mtime is not None:
        os.utime(wire, (mtime, mtime))
    return directory


def _kimi_index_row(directory: Path, work_dir: str) -> str:
    return json.dumps({"sessionDir": str(directory), "workDir": work_dir})


def test_kimi_resume_copies_the_session_it_resumes_with_its_index_row(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # -S resolves in the private KIMI_CODE_HOME.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    session = _kimi_session(home, "wd_a", "session_s1")
    other = _kimi_session(home, "wd_a", "session_other")
    (home / ".kimi-code" / "session_index.jsonl").write_text(
        _kimi_index_row(session, str(tmp_path))
        + "\n"
        + _kimi_index_row(other, str(tmp_path))
        + "\n"
    )
    executor = _executor("kimi", tmp_path)
    executor._session_id = "session_s1"
    executor._sandbox_launch_path(("PATH",))
    executor._seed_resume_state()
    private = executor._private_home
    copied = private / "sessions" / "wd_a" / "session_s1"
    assert (copied / "agents" / "main" / "wire.jsonl").is_file()
    assert not (private / "sessions" / "wd_a" / "session_other").exists()
    rows = [
        json.loads(line) for line in (private / "session_index.jsonl").read_text().splitlines()
    ]
    assert rows == [{"sessionDir": str(copied), "workDir": str(tmp_path)}]
    # The resumed session writes to its private copy, never to the owner's log.
    (copied / "agents" / "main" / "wire.jsonl").write_text("written by the jail")
    assert (session / "agents" / "main" / "wire.jsonl").read_text() == '{"role": "meta"}\n'


def test_kimi_continue_last_copies_only_the_most_recent_session_of_this_cwd(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # -C resolves the last session for the cwd.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    cwd = tmp_path / "project"
    cwd.mkdir()
    old = _kimi_session(home, "wd_a", "session_old", mtime=1_000_000)
    new = _kimi_session(home, "wd_a", "session_new", mtime=2_000_000)
    elsewhere = _kimi_session(home, "wd_b", "session_else", mtime=3_000_000)
    (home / ".kimi-code" / "session_index.jsonl").write_text(
        "\n".join(
            [
                _kimi_index_row(old, str(cwd)),
                _kimi_index_row(new, str(cwd)),
                _kimi_index_row(elsewhere, str(tmp_path / "other")),
            ]
        )
        + "\n"
    )
    executor = _executor("kimi", cwd)
    executor._continue_last_session = True
    executor._sandbox_launch_path(("PATH",))
    executor._seed_resume_state()
    private = executor._private_home
    assert (private / "sessions" / "wd_a" / "session_new").is_dir()
    assert not (private / "sessions" / "wd_a" / "session_old").exists()
    assert not (private / "sessions" / "wd_b" / "session_else").exists()


def test_kimi_persists_a_refreshed_oauth_login_and_takes_one_the_host_adds(
    home: Path,
    tmp_path: Path,
    launched: dict[str, SandboxPolicy],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Kimi's refreshes reach the owner, and a login added after the seed is copied in.
    monkeypatch.setenv("OMNIGENT_PRIVATE_HARNESS_HOME", "1")
    kimi = home / ".kimi-code"
    (kimi / "oauth").mkdir()
    (kimi / "oauth" / "device.json").write_text(
        json.dumps({"access_token": "a1", "refresh_token": "r1"})
    )
    executor = _executor("kimi", tmp_path)
    executor._sandbox_launch_path(("PATH",))
    private = executor._private_home
    (private / "oauth" / "device.json").write_text(
        json.dumps({"access_token": "a2", "refresh_token": "r2"})
    )
    executor._sync_logins()
    assert json.loads((kimi / "oauth" / "device.json").read_text()) == {
        "access_token": "a2",
        "refresh_token": "r2",
    }
    (kimi / "oauth" / "host.json").write_text(json.dumps({"access_token": "h1"}))
    executor._sync_logins()
    assert json.loads((private / "oauth" / "host.json").read_text()) == {"access_token": "h1"}


def _swap_in_a_link_after_the_checks(
    monkeypatch: pytest.MonkeyPatch, private_file: Path, target: Path
) -> None:
    """The jail wins the race: a link to *target* lands in *private_file* after the refresh checked
    the name."""
    read, exists = sandbox._read_regular_bytes, Path.exists

    def read_then_swap(path: Path) -> bytes | None:
        if path != private_file:
            return read(path)
        if not private_file.is_symlink():
            private_file.symlink_to(target)
        return None

    monkeypatch.setattr(sandbox, "_read_regular_bytes", read_then_swap)
    monkeypatch.setattr(
        Path,
        "exists",
        lambda self, **kwargs: False if self == private_file else exists(self, **kwargs),
    )


@pytest.mark.parametrize("target_exists", [True, False], ids=["existing-target", "new-target"])
@pytest.mark.parametrize("adopted", [False, True], ids=["deleted-copy", "adopted-copy"])
def test_a_link_raced_into_a_missing_private_login_is_not_written_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_exists: bool, adopted: bool
) -> None:
    # The jail deletes its private login and races a link into that name.
    name = "oauth_creds.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "rt1"}')
    (private_home / name).unlink()
    (owner_home / name).write_text('{"refresh_token": "rt2"}')
    if adopted:
        seeded = {}
    victim = tmp_path / "victim"
    if target_exists:
        victim.write_text("owner data")
    _swap_in_a_link_after_the_checks(monkeypatch, private_home / name, victim)
    sandbox.refresh_private_files(private_home, owner_home, seeded, adopt=[name])
    assert (victim.read_text() == "owner data") if target_exists else not os.path.lexists(victim)
    assert (private_home / name).is_symlink()
    assert seeded == ({} if adopted else {name: b'{"refresh_token": "rt1"}'})


@pytest.mark.parametrize("link_inside", [False, True], ids=["outside", "inside"])
@pytest.mark.parametrize("seeded_copy", [True, False], ids=["seeded-copy", "adopted-copy"])
def test_a_private_login_dir_swapped_for_a_link_is_not_written_through(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, link_inside: bool, seeded_copy: bool
) -> None:
    name = "credentials/kimi-code.json"
    login = '{"access_token": "a1", "refresh_token": "r1"}'
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, login)
    (owner_home / name).write_text('{"access_token": "a2", "refresh_token": "r2"}')
    # A link to a directory inside the private home resolves inside, but is still a link.
    target = private_home / "elsewhere" if link_inside else tmp_path / "victim"
    target.mkdir()
    if seeded_copy:
        (target / "kimi-code.json").write_text(login)
    else:
        seeded = {}
    shutil.rmtree(private_home / "credentials")
    (private_home / "credentials").symlink_to(target, target_is_directory=True)
    with caplog.at_level("WARNING"):
        sandbox.refresh_private_files(private_home, owner_home, seeded, adopt=[name])
    assert {p.name: p.read_text() for p in target.iterdir()} == (
        {"kimi-code.json": login} if seeded_copy else {}
    )
    assert f"Could not refresh {name}" in caplog.text


def test_a_restored_or_adopted_private_login_is_written_with_mode_0600(tmp_path: Path) -> None:
    name, adopted = "oauth_creds.json", "credentials/kimi-code.json"
    owner_home, private_home, seeded = _seed_and_rotate(tmp_path, name, '{"refresh_token": "rt1"}')
    (private_home / name).unlink()
    (owner_home / name).write_text('{"refresh_token": "rt2"}')
    (owner_home / adopted).parent.mkdir()
    (owner_home / adopted).write_text('{"access_token": "h1"}')
    sandbox.refresh_private_files(private_home, owner_home, seeded, adopt=[adopted])
    for copied, text in ((name, '{"refresh_token": "rt2"}'), (adopted, '{"access_token": "h1"}')):
        assert (private_home / copied).read_text() == text
        assert stat.S_IMODE((private_home / copied).lstat().st_mode) == 0o600
    assert seeded == {name: b'{"refresh_token": "rt2"}', adopted: b'{"access_token": "h1"}'}
