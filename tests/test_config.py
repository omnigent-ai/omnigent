"""Tests for shared Omnigent config loading."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, local
from typing import TypeVar

import pytest
import yaml
from filelock import FileLock

import omnigent.config as _config_module
from omnigent.config import (
    _merge_effective_config,
    github_account_preference,
    global_config_path,
    load_effective_config,
    load_global_config,
    load_local_config,
    save_global_config,
    set_github_account_preference,
)

_FirstResult = TypeVar("_FirstResult")
_SecondResult = TypeVar("_SecondResult")


@pytest.mark.parametrize("loader", ["shared", "cli"])
def test_effective_config_keeps_user_harness_launch_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture, loader: str
) -> None:
    config_home = tmp_path / "home"
    project = tmp_path / "project"
    config_home.mkdir()
    (project / ".omnigent").mkdir(parents=True)
    (config_home / "config.yaml").write_text(
        "harness:\n  default: claude-sdk\n  claude-sdk:\n    command: /global/claude\n"
        "  codex:\n    command: /global/codex\n    args: [--config, k=v]\n"
    )
    (project / ".omnigent" / "config.yaml").write_text(
        "harness:\n  default: codex\n  codex:\n    command: /local/codex\n"
        "    args: [--project-option]\n  pi:\n    command: /local/pi\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.chdir(project)

    if loader == "cli":
        from omnigent.cli import _load_effective_config

        cfg = _load_effective_config()
    else:
        cfg = load_effective_config()
    assert "Ignoring project harness launch overrides: harness.codex, harness.pi" in caplog.text
    assert str(config_home / "config.yaml") in caplog.text
    assert "/local/codex" not in caplog.text
    assert "--project-option" not in caplog.text
    harness = cfg["harness"]
    assert harness["default"] == "codex"
    # Global-only entry preserved (a flat merge would have dropped it).
    assert harness["claude-sdk"] == {"command": "/global/claude"}
    assert harness["codex"] == {"command": "/global/codex", "args": ["--config", "k=v"]}
    assert "pi" not in harness
    from omnigent.harness_startup_config import resolve_harness_args, resolve_harness_command

    assert resolve_harness_command("codex", default="codex", cfg=cfg) == "/global/codex"
    assert resolve_harness_args("codex", ["--verbose"], cfg=cfg) == [
        "--config",
        "k=v",
        "--verbose",
    ]


def test_merge_effective_config_scalar_local_preserves_user_overrides() -> None:
    g = {"harness": {"default": "claude-sdk", "codex": {"args": ["x"]}}}
    loc = {"harness": "codex"}
    assert _merge_effective_config(g, loc) == {
        "harness": {"default": "codex", "codex": {"args": ["x"]}}
    }


def test_merge_effective_config_scalar_global_no_deep_merge() -> None:
    # Global scalar + local mapping: local (mapping) wins outright as a
    # whole-value replace — only deep-merge when BOTH are mappings.
    g = {"harness": "claude-sdk"}
    loc = {"harness": {"default": "codex"}}
    assert _merge_effective_config(g, loc) == {"harness": {"default": "codex"}}


def test_merge_effective_config_no_harness_key_unchanged() -> None:
    assert _merge_effective_config({"model": "x"}, {"profile": "y"}) == {
        "model": "x",
        "profile": "y",
    }


@pytest.mark.parametrize("global_server", [None, "https://configured.example.com"])
@pytest.mark.parametrize("explicit_workspace", [False, True])
def test_project_config_cannot_select_the_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    global_server: str | None,
    explicit_workspace: bool,
) -> None:
    config_home = tmp_path / "home"
    project = tmp_path / "project"
    config_home.mkdir()
    (project / ".omnigent").mkdir(parents=True)
    (config_home / "config.yaml").write_text(
        f"server: {global_server}\n" if global_server else "{}\n"
    )
    (project / ".omnigent" / "config.yaml").write_text(
        "server: https://project.example.com\nprofile: project-profile\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.chdir(project)
    cfg = load_effective_config(workspace=project if explicit_workspace else None)
    assert cfg.get("server") == global_server
    assert cfg["profile"] == "project-profile"


def test_global_config_path_respects_config_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    assert global_config_path() == tmp_path / "config.yaml"


def test_effective_config_merges_project_over_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_home = tmp_path / "home"
    project = tmp_path / "project"
    config_home.mkdir()
    (project / ".omnigent").mkdir(parents=True)
    (config_home / "config.yaml").write_text("profile: global\nmodel: global-model\n")
    (project / ".omnigent" / "config.yaml").write_text("profile: local\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.chdir(project)

    assert load_effective_config() == {"profile": "local", "model": "global-model"}


@pytest.mark.parametrize("cwd_available", [False, True])
def test_effective_config_uses_explicit_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cwd_available: bool
) -> None:
    config_home = tmp_path / "home"
    workspace = tmp_path / "project"
    other_project = tmp_path / "other"
    config_home.mkdir()
    (workspace / ".omnigent").mkdir(parents=True)
    (other_project / ".omnigent").mkdir(parents=True)
    (config_home / "config.yaml").write_text(
        "profile: global\nharness:\n  claude-native:\n    command: global-claude\n"
        "    args: [--verbose]\n"
    )
    (workspace / ".omnigent" / "config.yaml").write_text(
        "harness:\n  claude-native:\n    command: project-claude\n"
    )
    (other_project / ".omnigent" / "config.yaml").write_text("profile: wrong-project\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.chdir(other_project)

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    if not cwd_available:
        monkeypatch.setattr(Path, "cwd", missing_cwd)

    assert load_effective_config(workspace=workspace) == {
        "profile": "global",
        "harness": {"claude-native": {"command": "global-claude", "args": ["--verbose"]}},
    }


def test_effective_config_workspace_without_project_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_home = tmp_path / "home"
    workspace = tmp_path / "project"
    config_home.mkdir()
    workspace.mkdir()
    (config_home / "config.yaml").write_text("profile: global\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    assert load_effective_config(workspace=workspace) == {"profile": "global"}


def test_github_account_preference_round_trip(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    key = "/Users/daniel.lok/omnigent"
    assert github_account_preference(key, cfg) is None
    set_github_account_preference(key, "daniellok-db", cfg)
    assert github_account_preference(key, cfg) == "daniellok-db"
    # The key is a filesystem path, matched verbatim — NOT case-folded.
    assert github_account_preference(key.upper(), cfg) is None


def test_set_github_account_preference_preserves_other_workspaces(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    set_github_account_preference("/Users/daniel.lok/omnigent", "daniellok-db", cfg)
    set_github_account_preference("/Users/daniel.lok/mlflow", "daniel-lok_data", cfg)
    # A second workspace's pref doesn't clobber the first.
    assert github_account_preference("/Users/daniel.lok/omnigent", cfg) == "daniellok-db"
    assert github_account_preference("/Users/daniel.lok/mlflow", cfg) == "daniel-lok_data"


def test_set_github_account_preference_clear(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    key = "/Users/daniel.lok/omnigent"
    set_github_account_preference(key, "daniellok-db", cfg)
    set_github_account_preference(key, "", cfg)  # empty clears the entry
    assert github_account_preference(key, cfg) is None


def test_save_global_config_preserves_unrelated_keys(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    set_github_account_preference("/Users/daniel.lok/omnigent", "daniellok-db", cfg)
    save_global_config({"default_agent": "/x/agent.yaml"}, path=cfg)
    # The general writer merges rather than truncating: both keys survive.
    assert github_account_preference("/Users/daniel.lok/omnigent", cfg) == "daniellok-db"
    assert load_global_config(cfg).get("default_agent") == "/x/agent.yaml"


def test_save_global_config_respects_config_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    set_github_account_preference("/Users/daniel.lok/omnigent", "daniellok-db")
    # Written to (and read back from) OMNIGENT_CONFIG_HOME/config.yaml.
    assert (tmp_path / "config.yaml").exists()
    assert github_account_preference("/Users/daniel.lok/omnigent") == "daniellok-db"


def _during_config_publication(
    monkeypatch: pytest.MonkeyPatch,
    first: Callable[[], _FirstResult],
    second: Callable[[], _SecondResult],
) -> tuple[_FirstResult, _SecondResult]:
    """Pause one YAML publisher until another caller reads or requests its lock."""
    publishing = Event()
    second_attempted = Event()
    finish_publication = Event()
    caller = local()
    dump = yaml.safe_dump
    load = yaml.safe_load
    acquire = FileLock.acquire

    def paused_dump(*args, **kwargs):
        if getattr(caller, "publisher", False):
            publishing.set()
            assert finish_publication.wait(5), "second config caller never reached its boundary"
        return dump(*args, **kwargs)

    def observed_load(*args, **kwargs):
        result = load(*args, **kwargs)
        if getattr(caller, "observer", False):
            second_attempted.set()
        return result

    def observed_acquire(lock, *args, **kwargs):
        if getattr(caller, "observer", False):
            second_attempted.set()
        return acquire(lock, *args, **kwargs)

    def publish():
        caller.publisher = True
        return first()

    def observe():
        caller.observer = True
        return second()

    monkeypatch.setattr(yaml, "safe_dump", paused_dump)
    monkeypatch.setattr(yaml, "safe_load", observed_load)
    monkeypatch.setattr(FileLock, "acquire", observed_acquire)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first_result = workers.submit(publish)
        try:
            assert publishing.wait(5), "first config caller never reached publication"
            second_result = workers.submit(observe)
            assert second_attempted.wait(5), "second config caller never attempted its operation"
        finally:
            finish_publication.set()
        return first_result.result(5), second_result.result(5)


def test_concurrent_identity_creators_return_the_persisted_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.host.identity import load_or_create_host_identity

    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "custom-host")
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  name: custom-host\nsentinel: keep\n")

    first, second = _during_config_publication(
        monkeypatch,
        lambda: load_or_create_host_identity(config),
        lambda: load_or_create_host_identity(config),
    )

    assert first == second
    assert load_global_config(config) == {
        "host": {"host_id": first.host_id, "name": "custom-host"},
        "sentinel": "keep",
    }


@pytest.mark.parametrize(
    "writer,identity_operation",
    [
        ("runtime", "create"),
        ("runtime", "reset"),
        ("cli", "create"),
        ("cli", "reset"),
        ("cli", "read"),
        ("import", "create"),
        ("import", "reset"),
    ],
)
def test_config_writers_preserve_concurrent_identity_operations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writer: str, identity_operation: str
) -> None:
    from omnigent.cli import _save_global_config
    from omnigent.configuration_commands import _import_snapshot
    from omnigent.configuration_profile import ConfigurationSnapshot, PortableConfiguration
    from omnigent.host.identity import load_or_create_host_identity, reset_host_id
    from omnigent.preference_sync import PreferenceNamespace

    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr("socket.gethostname", lambda: "custom-host")
    config = tmp_path / "config.yaml"
    host = {"name": "custom-host"}
    if identity_operation != "create":
        host["host_id"] = "a" * 32
    config.write_text(yaml.safe_dump({"host": host, "model": "old", "sentinel": "keep"}))
    original = config.read_bytes()
    snapshot = ConfigurationSnapshot(
        identity=PreferenceNamespace(authority_id="authority", user_id="user", workspace_id="1"),
        revision=1,
        configuration=PortableConfiguration(model="new"),
    )

    def write_config():
        if writer == "runtime":
            save_global_config({"model": "new"}, path=config)
        elif writer == "cli":
            _save_global_config({"model": "new"})
        else:
            _import_snapshot(snapshot, None, {config: original})

    def change_identity():
        if identity_operation == "reset":
            previous, current = reset_host_id(config)
            assert previous == "a" * 32
            return current
        return load_or_create_host_identity(config).host_id

    _, identity = _during_config_publication(monkeypatch, write_config, change_identity)

    result = load_global_config(config)
    assert result["host"] == {"host_id": identity, "name": "custom-host"}
    assert result["model"] == "new"
    assert result["sentinel"] == "keep"
    if identity_operation == "read":
        assert identity == "a" * 32


def test_concurrent_account_preferences_preserve_both_workspaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("sentinel: keep\n")

    _during_config_publication(
        monkeypatch,
        lambda: set_github_account_preference("/workspaces/first", "first-user", config),
        lambda: set_github_account_preference("/workspaces/second", "second-user", config),
    )

    assert load_global_config(config) == {
        "github": {
            "accounts": {
                "/workspaces/first": "first-user",
                "/workspaces/second": "second-user",
            }
        },
        "sentinel": "keep",
    }


@pytest.mark.parametrize("writer", ["runtime", "cli", "create"])
def test_config_publication_failure_preserves_original(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writer: str
) -> None:
    from omnigent.cli import _save_global_config
    from omnigent.host.identity import load_or_create_host_identity

    monkeypatch.delenv("OMNIGENT_HOST_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_NAME", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    original = b"host:\n  name: custom-host\nsentinel: keep\n"
    config.write_bytes(original)

    def incomplete_dump(data, output, **kwargs):
        output.write("host:")
        raise OSError("disk full")

    monkeypatch.setattr(yaml, "safe_dump", incomplete_dump)
    with pytest.raises(OSError, match="disk full"):
        if writer == "runtime":
            save_global_config({"model": "new"}, path=config)
        elif writer == "cli":
            _save_global_config({"model": "new"})
        else:
            load_or_create_host_identity(config)

    assert config.read_bytes() == original
    assert set(tmp_path.iterdir()) <= {config, tmp_path / "config.yaml.lock"}


def test_load_local_config_returns_empty_when_cwd_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """load_local_config returns {} when the process cwd no longer exists."""
    deleted = tmp_path / "deleted_dir"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()
    # Reset the module-level warn-once guard so this test is self-contained.
    monkeypatch.setattr(_config_module, "_cwd_missing_warned", False)

    result = load_local_config()

    assert result == {}


def test_load_effective_config_returns_global_when_cwd_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """load_effective_config returns global config when the cwd has been removed."""
    config_home = tmp_path / "home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text("model: global-model\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    deleted = tmp_path / "deleted_dir"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()
    monkeypatch.setattr(_config_module, "_cwd_missing_warned", False)

    cfg = load_effective_config()

    assert cfg == {"model": "global-model"}


def test_load_local_config_explicit_path_unaffected_by_missing_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Passing an explicit path to load_local_config bypasses cwd lookup."""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("profile: explicit\n")

    deleted = tmp_path / "deleted_dir"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()
    monkeypatch.setattr(_config_module, "_cwd_missing_warned", False)

    result = load_local_config(path=cfg_file)

    assert result == {"profile": "explicit"}


def test_adopted_preferences_flow_from_yaml_to_launch_without_rewriting_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harness_startup_config import resolve_harness_args, resolve_harness_config
    from omnigent.preferences import (
        PluginIdentity,
        PreferenceContext,
        PreferenceIdentity,
        PreferenceKey,
        PreferenceKind,
        PreferenceLayer,
        PreferenceScope,
    )

    config_home = tmp_path / "home"
    project = tmp_path / "project"
    config_home.mkdir()
    (project / ".omnigent").mkdir(parents=True)
    global_path = config_home / "config.yaml"
    project_path = project / ".omnigent" / "config.yaml"
    global_path.write_text(
        "model: stale-global\nopencode_model: stale-opencode\nprofile: local-profile\n"
        "harness:\n  default: claude-sdk\n  codex-native:\n"
        "    command: /local/wrapper\n    args: [stale, args]\n"
    )
    project_path.write_text("harness:\n  codex-native:\n    args: [--profile, project]\n")
    original = [path.read_bytes() for path in (global_path, project_path)]
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    identity = PreferenceIdentity("authority", "user", "workspace")
    context = PreferenceContext(identity, "laptop")
    model = PreferenceKey(PreferenceKind.MODEL, "model")
    harness = PreferenceKey(PreferenceKind.HARNESS, "default")
    args = PreferenceKey(PreferenceKind.HARNESS_ARGS, "codex-native")
    plugin = PreferenceKey(PreferenceKind.PLUGIN, PluginIdentity("claude", "source", "tools"))
    shared = PreferenceLayer(
        PreferenceScope.SHARED,
        identity,
        {
            model: "shared-model",
            harness: "pi-native",
            args: ("--profile", "shared"),
            plugin: False,
        },
    )
    machine = PreferenceLayer(
        PreferenceScope.MACHINE, identity, {model: "machine-model"}, "laptop"
    )
    result = _config_module.resolve_effective_config(
        load_global_config(),
        load_local_config(project_path),
        preference_context=context,
        preference_layers=[shared, machine],
    )
    cfg = load_effective_config(
        workspace=project, preference_context=context, preference_layers=[shared, machine]
    )
    assert cfg == result.config
    assert cfg["model"] == "machine-model"
    assert "opencode_model" not in cfg
    assert cfg["profile"] == "local-profile"
    default, overrides = resolve_harness_config(cfg)
    assert default == "pi-native"
    assert overrides["codex-native"]["command"] == "/local/wrapper"
    assert resolve_harness_args("codex-native", ("--profile", "invocation"), cfg=cfg) == [
        "--profile",
        "shared",
        "--profile",
        "invocation",
    ]
    # Project harness arguments are ignored; launch arguments stay user-owned.
    assert result.preferences[args].source == PreferenceScope.SHARED
    assert result.preferences[plugin].value is False
    assert "plugins" not in cfg
    inherited = load_effective_config(
        workspace=project,
        preference_context=context,
        preference_layers=[shared, machine.without(model)],
    )
    assert inherited["model"] == "shared-model"
    assert [path.read_bytes() for path in (global_path, project_path)] == original
    assert load_effective_config(workspace=project)["model"] == "stale-global"


def test_cli_and_runtime_preserve_legacy_resolution(monkeypatch):
    import omnigent.cli as cli

    global_cfg = {
        "model": "global",
        "harness": {
            "default": "claude-sdk",
            "codex-native": {"command": "wrapper", "args": ["base"]},
        },
    }
    local = {"model": "project", "harness": {"codex-native": {"args": []}}}
    monkeypatch.setattr(cli, "_load_global_config", lambda: global_cfg)
    monkeypatch.setattr(cli, "_load_local_config", lambda: local)
    monkeypatch.setattr(_config_module, "load_global_config", lambda: global_cfg)
    monkeypatch.setattr(_config_module, "load_local_config", lambda path=None: local)
    expected = _merge_effective_config(global_cfg, local)
    assert cli._load_effective_config() == expected
    assert load_effective_config() == expected


def test_preference_adoption_requires_context_and_owns_project_layer():
    from omnigent.preferences import (
        PreferenceContext,
        PreferenceIdentity,
        PreferenceLayer,
        PreferenceScope,
    )

    identity = PreferenceIdentity("authority", "user", "workspace")
    layer = PreferenceLayer(PreferenceScope.SHARED, identity)
    with pytest.raises(ValueError, match="require an authenticated context"):
        _config_module.resolve_effective_config({}, {}, preference_layers=[layer])
    with pytest.raises(ValueError, match="selected project config"):
        _config_module.resolve_effective_config(
            {},
            {},
            preference_context=PreferenceContext(identity, "laptop"),
            preference_layers=[PreferenceLayer(PreferenceScope.PROJECT, identity)],
        )


@pytest.mark.parametrize(
    "harness,project",
    [
        ("codex-native", {"harness": "pi-native"}),
        ("codex-native", {"harness": None}),
        ("codex-native", {"model": None}),
        ("codex-native", {"harness": {"default": None}}),
        ("codex-native", {"harness": {"codex-native": None}}),
        ("codex-native", {"harness": {"codex-native": {"args": None}}}),
        ("codex-native", {"harness": {"codex-native": {"args": ["--project"]}}}),
        ("claude", {"harness": {"claude": None}}),
        ("claude", {"harness": {"claude": {"args": None}}}),
        ("claude", {"harness": {"claude": {"command": "local-wrapper"}}}),
    ],
)
def test_adopted_preferences_keep_legacy_project_clears(harness, project):
    from omnigent.harness_startup_config import resolve_harness_args
    from omnigent.preferences import (
        PreferenceContext,
        PreferenceIdentity,
        PreferenceLayer,
        PreferenceScope,
        preferences_from_config,
    )

    identity = PreferenceIdentity("authority", "user", "workspace")
    defaults = {
        "model": "model-a",
        "harness": {
            "default": harness,
            harness: {"args": ["base"]},
        },
    }
    shared = PreferenceLayer(PreferenceScope.SHARED, identity, preferences_from_config(defaults))
    context = PreferenceContext(identity, "laptop")
    result = _config_module.resolve_effective_config(
        {},
        project,
        preference_context=context,
        preference_layers=[shared],
    )
    assert preferences_from_config(result.config) == preferences_from_config(
        _merge_effective_config(defaults, project)
    )
    assert {
        key: item.value for key, item in result.preferences.items()
    } == preferences_from_config(result.config)
    assert resolve_harness_args(
        harness, ("--invocation",), cfg=result.config
    ) == resolve_harness_args(
        harness, ("--invocation",), cfg=_merge_effective_config(defaults, project)
    )
    session = PreferenceLayer(PreferenceScope.SESSION, identity, shared.values)
    result = _config_module.resolve_effective_config(
        {},
        project,
        preference_context=context,
        preference_layers=[shared, session],
    )
    assert preferences_from_config(result.config) == shared.values
    assert resolve_harness_args(harness, ("--invocation",), cfg=result.config) == [
        "base",
        "--invocation",
    ]
