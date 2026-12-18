"""Codex remote-resume compatibility for CLI spellings and user profiles."""

import json
import ntpath
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import tomlkit

from omnigent.errors import ErrorCategory, ErrorImpact, classify_exception
from omnigent.harnesses.codex_native import app_server, launch_args
from omnigent.harnesses.codex_native.launch_args import (
    absolute_codex_path,
    canonical_codex_launch_args,
    codex_config_profile,
    materialize_codex_config_profile,
    redact_codex_launch_args,
    without_codex_positional_prompt,
)
from omnigent.runtime import filesystem_registry


def test_codex_paths_expand_home_without_resolving_symlinks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    assert absolute_codex_path("link/file", tmp_path) == str(link / "file")
    assert absolute_codex_path("~/link/file", tmp_path / "other") == str(link / "file")


def test_codex_paths_expand_windows_home_with_either_separator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USERPROFILE", r"C:\Users\test")
    monkeypatch.setattr(launch_args, "os", SimpleNamespace(path=ntpath, sep="\\"))
    for path in ("~/rules.md", "~\\rules.md"):
        assert absolute_codex_path(path, Path("D:/codex")) == r"C:\Users\test\rules.md"
    assert absolute_codex_path("~other/rules.md", Path("D:/codex")) == r"D:\codex\~other\rules.md"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("--yolo",), {"approvalPolicy": "never", "sandbox": "danger-full-access"}),
        (
            ("--approve-for-me",),
            {
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "approvalsReviewer": "auto_review",
            },
        ),
        (
            ("--not-so-yolo",),
            {
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "approvalsReviewer": "auto_review",
            },
        ),
        (("-sread-only", "-anever"), {"sandbox": "read-only", "approvalPolicy": "never"}),
        (("-s=read-only", "-a=never"), {"sandbox": "read-only", "approvalPolicy": "never"}),
        (
            ("-csandbox_workspace_write.network_access=false", "-anever"),
            {
                "approvalPolicy": "never",
                "config": {"sandbox_workspace_write.network_access": False},
            },
        ),
        (("-auntrusted", "-capproval_policy=never"), {"approvalPolicy": "untrusted"}),
        (
            ("--not-so-yolo", "-capprovals_reviewer=user", "-anever"),
            {
                "approvalPolicy": "never",
                "approvalsReviewer": "auto_review",
                "sandbox": "workspace-write",
            },
        ),
    ],
)
def test_remote_resume_option_spellings(args: tuple[str, ...], expected: dict) -> None:
    assert app_server._codex_resume_permission_params(args) == expected
    assert app_server.build_codex_remote_args(
        codex_args=args, thread_id="thread-test", remote_url="ws://127.0.0.1:9876"
    ) == ["resume", "--remote", "ws://127.0.0.1:9876", "thread-test"]


@pytest.mark.parametrize(
    "args",
    [
        ("--profile", "strict"),
        ("--profile=strict",),
        ("-p", "strict"),
        ("-p=strict",),
        ("-pstrict",),
    ],
)
def test_profile_selector_applied_by_server_not_terminal(args: tuple[str, ...]) -> None:
    assert codex_config_profile(args) == "strict"
    assert app_server._codex_resume_permission_params(args) == {}
    for thread_id in (None, "thread-test"):
        result = app_server.build_codex_remote_args(
            codex_args=args, thread_id=thread_id, remote_url="ws://127.0.0.1:9876"
        )
        assert "strict" not in result
        assert "-c" not in result


def test_options_do_not_parse_values_or_prompt() -> None:
    args = ("-c", 'developer_instructions="--yolo -sread-only"', "--", "-pstrict", "--yolo")
    assert canonical_codex_launch_args(args) == list(args)
    assert codex_config_profile(args) is None


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("Reply with INITIAL_ONCE",), []),
        (("--model", "gpt-5.4-mini", "Reply with INITIAL_ONCE"), ["--model", "gpt-5.4-mini"]),
        # Option values that look like prompts or subcommands are kept.
        (("-m", "app-server", "fix the tests"), ["-m", "app-server"]),
        (
            ("--model=gpt-5.4-mini", "--search", "fix the tests"),
            ["--model=gpt-5.4-mini", "--search"],
        ),
        (
            ("-sread-only", "-c", 'model="gpt-5.4"', "fix it"),
            ["-s", "read-only", "-c", 'model="gpt-5.4"'],
        ),
        (
            ("--add-dir", "/tmp/shared", "--image", "shot.png", "describe"),
            ["--add-dir", "/tmp/shared", "--image", "shot.png"],
        ),
        # ``--remote-auth-token-env`` takes a value; its env-var name must be
        # kept, not dropped as the prompt (dropping it would leave a dangling
        # flag that swallows the ``resume`` subcommand on cold resume).
        (
            ("--remote-auth-token-env", "CODEX_REMOTE_TOKEN", "initial prompt"),
            ["--remote-auth-token-env", "CODEX_REMOTE_TOKEN"],
        ),
        # Everything after ``--`` is prompt text, as is the ``-`` stdin marker.
        (("-c", 'model="gpt-5.4"', "--", "--yolo", "fix it"), ["-c", 'model="gpt-5.4"']),
        (("--model", "gpt-5.4-mini", "-"), ["--model", "gpt-5.4-mini"]),
        ((), []),
    ],
)
def test_without_codex_positional_prompt_keeps_options(
    args: tuple[str, ...], expected: list[str]
) -> None:
    assert without_codex_positional_prompt(args) == expected


@pytest.mark.parametrize("profile", ["../other", "/tmp/other", "", "two/parts"])
def test_invalid_profile_names(profile: str) -> None:
    with pytest.raises(ValueError):
        codex_config_profile(("--profile", profile))


@pytest.mark.parametrize("version", [None, (0, 134, 0), (0, 154, 0), (0, 155, 0)])
def test_profile_materialization_preserves_layers_and_private_edits(
    tmp_path: Path, version: tuple[int, int, int] | None
) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    original = (
        'approval_policy="untrusted"\nmodel="base-model"\n'
        '[sandbox_workspace_write]\nnetwork_access=false\nwritable_roots=["/base"]\n'
    )
    (source / "config.toml").write_text(original)
    (private / "config.toml").write_text(original)
    (source / "strict.config.toml").write_text(
        'sandbox_mode="read-only"\nmodel="profile-model"\n[sandbox_workspace_write]\nwritable_roots=["/profile"]\n'
    )
    materialize_codex_config_profile(private, source, "strict", codex_version=version)
    config = tomlkit.parse((private / "config.toml").read_text())
    assert config["approval_policy"] == "untrusted"
    assert config["sandbox_mode"] == "read-only"
    assert config["model"] == "profile-model"
    assert config["sandbox_workspace_write"] == {
        "network_access": False,
        "writable_roots": ["/profile"],
    }
    config["model"] = "edited-model"
    (private / "config.toml").write_text(tomlkit.dumps(config))
    materialize_codex_config_profile(private, source, None, codex_version=version)
    restored = tomlkit.parse((private / "config.toml").read_text())
    assert "sandbox_mode" not in restored
    assert restored["model"] == "edited-model"
    assert restored["sandbox_workspace_write"]["writable_roots"] == ["/base"]
    assert (source / "config.toml").read_text() == original


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ["-c", "one=1", "--config", "two=2", "-cthree=3", "--config=four=4", "-c=five=5"],
            ["one=1", "two=2", "three=3", "four=4", "five=5"],
        ),
        (["--model", "--config=not-an-option", "-c", "real=1"], ["real=1"]),
        (["--remote-auth-token-env", "-c", "--config=real=1"], ["real=1"]),
        (["-c", "before=1", "--", "--config=after=2"], ["before=1"]),
    ],
)
def test_config_overrides_follow_cli_order_and_skip_unrelated_values(args, expected) -> None:
    assert launch_args.codex_config_overrides(args) == expected


def test_missing_profile_does_not_mutate_private_config(tmp_path: Path) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    original = 'sandbox_mode="read-only"\n'
    (private / "config.toml").write_text(original)
    with pytest.raises(FileNotFoundError):
        materialize_codex_config_profile(private, source, "missing", codex_version=(0, 155, 0))
    assert (private / "config.toml").read_text() == original


@pytest.mark.parametrize("operation", ["apply", "switch", "remove"])
@pytest.mark.parametrize("failed_replace", [1, 2, 3])
def test_profile_update_recovers_after_interrupted_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    failed_replace: int,
) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    config_path = private / "config.toml"
    config_path.write_text('model="base"\nsandbox_mode="read-only"\n')
    (source / "first.config.toml").write_text('model="first"\nsandbox_mode="workspace-write"\n')
    (source / "second.config.toml").write_text('model="second"\napproval_policy="never"\n')
    if operation != "apply":
        materialize_codex_config_profile(private, source, "first", codex_version=(0, 155, 0))
        config = tomlkit.parse(config_path.read_text())
        config["model"] = "edited"
        config_path.write_text(tomlkit.dumps(config))
    selected = {"apply": "first", "switch": "second", "remove": None}[operation]
    replace = launch_args.os.replace
    attempts = 0

    def fail_replace(source_path: str, destination: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == failed_replace:
            raise OSError("injected write failure")
        replace(source_path, destination)

    with monkeypatch.context() as fault:
        fault.setattr(launch_args.os, "replace", fail_replace)
        with pytest.raises(OSError, match="injected write failure"):
            materialize_codex_config_profile(private, source, selected, codex_version=(0, 155, 0))
    assert sorted(path.name for path in private.iterdir()) in (
        ["config.toml"],
        [".omnigent-config-profile.toml", "config.toml"],
    )
    materialize_codex_config_profile(private, source, selected, codex_version=(0, 155, 0))
    effective = tomlkit.parse(config_path.read_text()).unwrap()
    assert (
        effective["model"] == {"apply": "first", "switch": "second", "remove": "edited"}[operation]
    )
    assert effective["sandbox_mode"] == (
        "workspace-write" if operation == "apply" else "read-only"
    )
    materialize_codex_config_profile(private, source, None, codex_version=(0, 155, 0))
    assert tomlkit.parse(config_path.read_text()).unwrap() == {
        "model": "base" if operation == "apply" else "edited",
        "sandbox_mode": "read-only",
    }
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert (private / ".omnigent-config-profile.toml").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "state",
    ["invalid=[", "", "base=1\n[applied]\n", "[base]\n", "pending=1\n[base]\n[applied]\n"],
)
def test_malformed_profile_state_preserves_both_files(tmp_path: Path, state: str) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    config_path = private / "config.toml"
    config_path.write_text('model="base"\n')
    state_path = private / ".omnigent-config-profile.toml"
    state_path.write_text(state)
    with pytest.raises(ValueError, match="Invalid Codex profile state"):
        materialize_codex_config_profile(private, source, None, codex_version=(0, 155, 0))
    assert config_path.read_text() == 'model="base"\n'
    assert state_path.read_text() == state


def test_pending_profile_state_rejects_unexpected_config_without_writing(tmp_path: Path) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    config_path = private / "config.toml"
    original = 'model="concurrent-edit"\n'
    config_path.write_text(original)
    state_path = private / ".omnigent-config-profile.toml"
    state = tomlkit.dumps(
        {"base": {"model": "base"}, "applied": {"model": "base"}, "pending": {"model": "profile"}}
    )
    state_path.write_text(state)
    with pytest.raises(ValueError, match="incomplete profile update"):
        materialize_codex_config_profile(private, source, None, codex_version=(0, 155, 0))
    assert config_path.read_text() == original
    assert state_path.read_text() == state


def test_profile_replaces_config_symlink_without_changing_source(tmp_path: Path) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    original = 'model="base"\n'
    (source / "config.toml").write_text(original)
    (source / "strict.config.toml").write_text('model="profile"\n')
    (private / "config.toml").symlink_to(source / "config.toml")
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 155, 0))
    assert not (private / "config.toml").is_symlink()
    assert (source / "config.toml").read_text() == original


def test_profile_reapplication_retains_private_edits_for_removal(tmp_path: Path) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    config_path = private / "config.toml"
    config_path.write_text('model="base"\n')
    (source / "strict.config.toml").write_text('model="profile"\n')
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 155, 0))
    config_path.write_text('model="edited"\n')
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 155, 0))
    assert tomlkit.parse(config_path.read_text())["model"] == "profile"
    materialize_codex_config_profile(private, source, None, codex_version=(0, 155, 0))
    assert tomlkit.parse(config_path.read_text())["model"] == "edited"


def test_profile_paths_keep_source_origin_and_symbolic_permission_keys(tmp_path: Path) -> None:
    source = tmp_path / "source"
    private = tmp_path / "private"
    source.mkdir()
    private.mkdir()
    profile = {
        "model_instructions_file": "instructions.md",
        "model_catalog_json": "catalog.json",
        "sandbox_workspace_write": {"writable_roots": ["output"]},
        "agents": {"reviewer": {"config_file": "agents/reviewer.toml"}},
        "skills": {"config": [{"path": "skills/review", "enabled": True}]},
        "model_providers": {"fixture": {"auth": {"cwd": "auth"}}},
        "otel": {"exporter": {"otlp-http": {"tls": {"ca-certificate": "ca.pem"}}}},
        "permissions": {"strict": {"filesystem": {":workspace_roots": {"src/**": "read"}}}},
        "mcp_servers": {"fixture": {"cwd": "relative-tool-cwd", "command": "tool"}},
        "developer_instructions": "instructions.md",
    }
    original = tomlkit.dumps(profile)
    (source / "strict.config.toml").write_text(original)
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 155, 0))
    config = tomlkit.parse((private / "config.toml").read_text()).unwrap()
    assert config["model_instructions_file"] == str(source / "instructions.md")
    assert config["model_catalog_json"] == str(source / "catalog.json")
    assert config["sandbox_workspace_write"]["writable_roots"] == [str(source / "output")]
    assert config["agents"]["reviewer"]["config_file"] == str(source / "agents/reviewer.toml")
    assert config["skills"]["config"][0]["path"] == str(source / "skills/review")
    assert config["model_providers"]["fixture"]["auth"]["cwd"] == str(source / "auth")
    assert config["otel"]["exporter"]["otlp-http"]["tls"]["ca-certificate"] == str(
        source / "ca.pem"
    )
    assert config["permissions"] == profile["permissions"]
    assert config["mcp_servers"] == profile["mcp_servers"]
    assert config["developer_instructions"] == profile["developer_instructions"]
    assert (source / "strict.config.toml").read_text() == original


async def test_remote_resume_add_dir_preserves_configured_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = AsyncMock()
    client.request.return_value = {
        "result": {"config": {"sandbox_workspace_write": {"writable_roots": ["/configured"]}}}
    }
    monkeypatch.setattr(app_server, "client_for_transport", lambda *args, **kwargs: client)
    args = (
        "--add-dir=extra",
        "--add-dir",
        "/second",
        "-sworkspace-write",
        "-c",
        "sandbox_workspace_write.network_access=false",
    )
    await app_server.preload_codex_thread_for_resume(
        "ws://127.0.0.1:9876", "thread-test", terminal_launch_args=args, cwd=tmp_path
    )
    resume = client.request.call_args_list[-1].args[1]
    assert resume["runtimeWorkspaceRoots"] == [
        str(tmp_path),
        str(tmp_path / "extra"),
        "/second",
        "/configured",
    ]
    assert resume["config"]["sandbox_workspace_write.network_access"] is False
    assert app_server.build_codex_remote_args(
        codex_args=args, thread_id="thread-test", remote_url="ws://127.0.0.1:9876"
    ) == ["resume", "--remote", "ws://127.0.0.1:9876", "thread-test"]


def test_fresh_remote_tui_leaves_add_dir_to_the_app_server(tmp_path: Path) -> None:
    """Codex exits on ``--add-dir`` with ``--remote``, so only the server sees the roots."""
    args = (
        "summarize the attached notes",
        "--add-dir=notes",
        "--cd",
        "app",
        "--add-dir",
        "/shared",
        "-sworkspace-write",
        "-c",
        'model="--add-dir"',
    )

    assert launch_args.codex_workspace_roots(args, tmp_path) == (
        tmp_path / "app",
        [str(tmp_path / "app" / "notes"), "/shared"],
    )
    assert app_server.build_codex_remote_args(
        codex_args=args, thread_id=None, remote_url="ws://127.0.0.1:9876"
    ) == [
        "summarize the attached notes",
        "--cd",
        "app",
        "-s",
        "workspace-write",
        "-c",
        'model="--add-dir"',
        "--remote",
        "ws://127.0.0.1:9876",
    ]


def test_add_dir_parsing_stops_at_the_prompt_separator(tmp_path: Path) -> None:
    args = ("--add-dir", "notes", "--", "--add-dir", "prompt text")

    assert launch_args.codex_workspace_roots(args, tmp_path) == (
        tmp_path,
        [str(tmp_path / "notes")],
    )
    assert launch_args.without_codex_add_dirs(args) == ["--", "--add-dir", "prompt text"]


@pytest.mark.parametrize("args", [("--add-dir",), ("--add-dir", "--model", "gpt"), ("-C",)])
def test_add_dir_without_a_directory_is_rejected(args: tuple[str, ...], tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a directory"):
        launch_args.codex_workspace_roots(args, tmp_path)


def test_profile_legacy_selection_overrides_base_named_selection(tmp_path: Path) -> None:
    private = tmp_path / "private"
    source = tmp_path / "source"
    private.mkdir()
    source.mkdir()
    (private / "config.toml").write_text('default_permissions=":danger-full-access"\n')
    (source / "strict.config.toml").write_text('sandbox_mode="read-only"\n')
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 155, 0))
    config = tomlkit.parse((private / "config.toml").read_text())
    assert config["sandbox_mode"] == "read-only"
    assert "default_permissions" not in config
    materialize_codex_config_profile(private, source, None, codex_version=(0, 155, 0))
    assert (
        tomlkit.parse((private / "config.toml").read_text())["default_permissions"]
        == ":danger-full-access"
    )


def test_legacy_codex_profile_materialization(tmp_path: Path) -> None:
    private = tmp_path / "private"
    source = tmp_path / "source"
    private.mkdir()
    source.mkdir()
    (private / "config.toml").write_text('[profiles.strict]\nsandbox_mode="read-only"\n')
    materialize_codex_config_profile(private, source, "strict", codex_version=(0, 133, 0))
    assert tomlkit.parse((private / "config.toml").read_text())["sandbox_mode"] == "read-only"


async def test_remote_resume_named_permissions_add_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = AsyncMock()
    client.request.return_value = {
        "result": {
            "config": {
                "default_permissions": "restricted",
                "sandbox_workspace_write": {"writable_roots": ["/inactive-legacy-root"]},
            }
        }
    }
    monkeypatch.setattr(app_server, "client_for_transport", lambda *args, **kwargs: client)
    await app_server.preload_codex_thread_for_resume(
        "ws://127.0.0.1:9876",
        "thread-test",
        cwd=tmp_path,
        terminal_launch_args=("--add-dir=extra", "-cdefault_permissions=restricted"),
    )
    params = client.request.call_args_list[-1].args[1]
    assert params["permissions"] == "restricted"
    assert params["runtimeWorkspaceRoots"] == [str(tmp_path), str(tmp_path / "extra")]


async def test_remote_resume_config_read_failure_does_not_discard_add_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = AsyncMock()
    client.request.side_effect = RuntimeError("config unavailable")
    monkeypatch.setattr(app_server, "client_for_transport", lambda *args, **kwargs: client)
    with pytest.raises(RuntimeError, match="config unavailable"):
        await app_server.preload_codex_thread_for_resume(
            "ws://127.0.0.1:9876",
            "thread-test",
            cwd=tmp_path,
            terminal_launch_args=("--add-dir=extra",),
        )
    client.close.assert_awaited_once()
    assert client.request.call_count == 1


async def test_remote_resume_relative_config_roots_are_absolute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = AsyncMock()
    client.request.return_value = {"result": {"config": {}}}
    monkeypatch.setattr(app_server, "client_for_transport", lambda *args, **kwargs: client)
    await app_server.preload_codex_thread_for_resume(
        "ws://127.0.0.1:9876",
        "thread-test",
        cwd=tmp_path,
        terminal_launch_args=(
            "--add-dir=extra",
            "-sworkspace-write",
            '-csandbox_workspace_write.writable_roots=["relative-output"]',
        ),
    )
    params = client.request.call_args_list[-1].args[1]
    assert params["runtimeWorkspaceRoots"] == [
        str(tmp_path),
        str(tmp_path / "extra"),
        str(tmp_path / "relative-output"),
    ]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(
            [
                "OPENAI_API_KEY=sk-live-secret",
                "codex",
                "--",
                "--dangerously-bypass-hook-trust",
                "resume",
                "--remote",
                "ws://user:pw@127.0.0.1:4321/ws?token=abc",
                "019e96aa-0be2-7343-8d3b-6f914d60936b",
            ],
            [
                "OPENAI_API_KEY=***",
                "codex",
                "--",
                "--dangerously-bypass-hook-trust",
                "resume",
                "--remote",
                "ws://127.0.0.1:4321/ws",
                "019e96aa-0be2-7343-8d3b-6f914d60936b",
            ],
            id="env-wrapper-and-url",
        ),
        pytest.param(
            [
                "-c",
                'model="gpt-5.4-mini"',
                "-c",
                'model_providers.gateway.api_key="k"',
                "--config=approval_policy=never",
                '-cbase_url="https://h"',
                "--config",
                "sandbox_mode",
                "--add-dir",
                "/tmp/extra",
                "-c",
            ],
            [
                "-c",
                'model="gpt-5.4-mini"',
                "-c",
                "model_providers.gateway.api_key=***",
                "--config=approval_policy=never",
                "-cbase_url=***",
                "--config",
                "sandbox_mode",
                "--add-dir",
                "/tmp/extra",
                "-c",
            ],
            id="config-overrides",
        ),
        pytest.param(
            [
                "codex",
                "--remote=ws://user:pw@127.0.0.1:4321/ws?sig=secret",
                "--cd=/tmp/work",
                "resume",
            ],
            [
                "codex",
                "--remote=ws://127.0.0.1:4321/ws",
                "--cd=/tmp/work",
                "resume",
            ],
            id="attached-url-option",
        ),
        pytest.param(
            ["codex", "--remote", "ws://[broken", "-c", 'endpoint="ws://[broken'],
            ["codex", "--remote", "***", "-c", "endpoint=***"],
            id="malformed-url-never-raises",
        ),
    ],
)
def test_redact_codex_launch_args_masks_secret_bearing_values(
    args: list[str], expected: list[str]
) -> None:
    assert redact_codex_launch_args(args) == expected


@pytest.mark.parametrize(
    "reserved_args",
    [
        ["app-server", "--listen", "ws://127.0.0.1:7100"],
        ["--remote", "ws://127.0.0.1:57831"],
        ["--remote=ws://127.0.0.1:57831"],
        ["--listen=ws://127.0.0.1:7100"],
        ["--remote-control=ws://127.0.0.1:57831"],
        ["--remote-control", "ws://127.0.0.1:57831"],
        # The real OpenUI-sidecar shape: app-server + --listen + MCP + a
        # trailing --remote, all handed in as pass-through args.
        [
            "app-server",
            "--listen",
            "ws://127.0.0.1:7100",
            "-c",
            "mcp_servers.openui.command=bun",
            "--remote",
            "ws://127.0.0.1:57831",
        ],
    ],
)
def test_reject_reserved_codex_transport_args_rejects(reserved_args: list[str]) -> None:
    """Pass-through args that re-select/attach the runner-owned transport are rejected.

    These compose an incoherent argv (``codex app-server … --remote``) that clap
    exits 2 on, so the thread never starts; reject them at build time instead.
    """
    assert (
        launch_args.reserved_codex_transport_arg(reserved_args)
        == reserved_args[0].split("=", 1)[0]
    )
    with pytest.raises(ValueError, match="runner-owned Codex transport") as caught:
        launch_args.reject_reserved_codex_transport_args(reserved_args)
    assert classify_exception(caught.value) == (ErrorCategory.CONFIG, ErrorImpact.BLOCKING)
    assert "Start a new Codex session without" in str(caught.value)
    assert "ws://" not in str(caught.value)
    with pytest.raises(ValueError, match="runner-owned Codex transport"):
        app_server.build_codex_remote_args(
            codex_args=tuple(reserved_args),
            thread_id=None,
            remote_url="ws://127.0.0.1:9876",
        )


def test_build_codex_native_server_rejects_transport_args_before_cli_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unexpected_discovery() -> None:
        pytest.fail("invalid saved arguments must fail before preparing an app-server")

    monkeypatch.setattr(app_server, "_find_codex_cli", unexpected_discovery)
    with pytest.raises(ValueError, match="runner-owned Codex transport"):
        app_server.build_codex_native_server(
            socket_path=tmp_path / "codex.sock",
            codex_home=tmp_path / "codex-home",
            cwd=tmp_path,
            model=None,
            profile=None,
            bridge_dir=tmp_path / "bridge",
            ap_server_url=None,
            ap_auth_headers={},
            terminal_launch_args=("app-server", "--listen", "ws://127.0.0.1:7100"),
        )


@pytest.mark.parametrize(
    "allowed_args",
    [
        [],
        # ``app-server`` as an option VALUE is not the subcommand — must pass.
        ["--model", "app-server"],
        ["--model=app-server"],
        ["-c", "model=app-server"],
        # Normal permission presets and config overrides are unaffected.
        ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
        ["--dangerously-bypass-approvals-and-sandbox"],
        # Tokens after the ``--`` prompt separator are left alone.
        ["--", "app-server", "--remote"],
    ],
)
def test_reject_reserved_codex_transport_args_allows(allowed_args: list[str]) -> None:
    """Legitimate pass-through args — including ``app-server`` as a value — pass."""
    assert launch_args.reserved_codex_transport_arg(allowed_args) is None
    launch_args.reject_reserved_codex_transport_args(allowed_args)  # does not raise
    result = app_server.build_codex_remote_args(
        codex_args=tuple(allowed_args),
        thread_id=None,
        remote_url="ws://127.0.0.1:9876",
    )
    # Omnigent still appends exactly its own single attach.
    assert result[-2:] == ["--remote", "ws://127.0.0.1:9876"]


def _make_linked_worktree(tmp_path: Path, name: str = "feature") -> tuple[Path, Path, Path]:
    common_dir = tmp_path / "repo" / ".git"
    (common_dir / "objects").mkdir(parents=True)
    (common_dir / "refs").mkdir()
    (common_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    worktree_git_dir = common_dir / "worktrees" / name
    worktree_git_dir.mkdir(parents=True)
    workspace = tmp_path / name
    workspace.mkdir()
    (worktree_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (worktree_git_dir / "gitdir").write_text(f"{workspace / '.git'}\n", encoding="utf-8")
    (workspace / ".git").write_text(f"gitdir: {worktree_git_dir}\n", encoding="utf-8")
    return workspace, worktree_git_dir.resolve(), common_dir.resolve()


def test_linked_worktree_git_dir_validates_worktree_metadata_only(tmp_path: Path) -> None:
    workspace, worktree_git_dir, common_dir = _make_linked_worktree(tmp_path)
    assert filesystem_registry.linked_worktree_git_dir(workspace) == worktree_git_dir
    assert filesystem_registry.linked_worktree_git_dir(workspace) != common_dir

    normal_repo = tmp_path / "normal"
    (normal_repo / ".git").mkdir(parents=True)
    assert filesystem_registry.linked_worktree_git_dir(normal_repo) is None

    (worktree_git_dir / "gitdir").write_text(str(tmp_path / "other" / ".git"), encoding="utf-8")
    assert filesystem_registry.linked_worktree_git_dir(workspace) is None

    (worktree_git_dir / "gitdir").write_text(f"{workspace / '.git'}\n", encoding="utf-8")
    (worktree_git_dir / "commondir").unlink()
    assert filesystem_registry.linked_worktree_git_dir(workspace) is None


def test_codex_workspace_roots_includes_linked_worktree_git_dir(tmp_path: Path) -> None:
    workspace, worktree_git_dir, common_dir = _make_linked_worktree(tmp_path)
    effective_cwd, roots = launch_args.codex_workspace_roots(
        ("--add-dir", "extra", "--add-dir", str(worktree_git_dir)),
        workspace,
    )
    assert effective_cwd == workspace
    assert roots == [str(workspace / "extra"), str(worktree_git_dir)]
    assert str(common_dir) not in roots


def test_build_codex_remote_args_preserves_writable_roots_with_worktree(tmp_path: Path) -> None:
    workspace, worktree_git_dir, _common_dir = _make_linked_worktree(tmp_path)
    configured = str(tmp_path / "configured")
    configured_json = json.dumps([configured])
    args = (
        "--add-dir",
        "extra",
        "-c",
        f"sandbox_workspace_write.writable_roots={configured_json}",
        "--",
        "hello",
    )
    result = app_server.build_codex_remote_args(
        codex_args=args,
        thread_id=None,
        remote_url="ws://127.0.0.1:9876",
        cwd=workspace,
    )
    expected_roots = json.dumps([configured, str(workspace / "extra"), str(worktree_git_dir)])
    assert result == [
        "-c",
        f"sandbox_workspace_write.writable_roots={configured_json}",
        "-c",
        f"sandbox_workspace_write.writable_roots={expected_roots}",
        "--",
        "hello",
        "--remote",
        "ws://127.0.0.1:9876",
    ]
    plain = app_server.build_codex_remote_args(
        codex_args=("--model", "gpt-test"),
        thread_id=None,
        remote_url="ws://127.0.0.1:9876",
        cwd=workspace,
    )
    assert plain == ["--model", "gpt-test", "--remote", "ws://127.0.0.1:9876"]
