"""Caller composition, terminal filesystem selection, and per-terminal ownership."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.harnesses.claude_native import caller_settings as settings
from omnigent.harnesses.claude_native import settings_validation as validation
from omnigent.host.harness_startup import env_wrapper_launch
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.inner.terminal import TerminalInstance
from omnigent.terminals import program_status
from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until_async


def _instance(tmp_path: Path, args: list[str], *, name: str = "terminal") -> TerminalInstance:
    private = tmp_path / name
    private.mkdir(mode=0o700)
    return TerminalInstance(
        name="claude",
        session_key=name,
        command="claude",
        args=args,
        socket_path=private / "tmux.sock",
        private_dir=private,
        os_env=Mock(cwd=tmp_path),
        inherit_env=False,
        env={"PATH": os.defpath},
    )


@pytest.fixture
def validator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    validate = AsyncMock()
    monkeypatch.setattr(validation, "validate_caller_settings", validate)
    return validate


def test_merge_keeps_order_bridge_controls_and_caller_status_metadata(tmp_path: Path) -> None:
    before = {"type": "command", "command": "first"}
    after = {"type": "command", "command": "second"}
    bridge = {"type": "command", "command": "bridge"}
    merged = settings._merge_caller_settings(
        {
            "env": {"BRIDGE": "required"},
            "hooks": {"Stop": [bridge]},
            "permissions": {"allow": ["Read"]},
            "deniedMcpServers": [{"serverName": "saved"}],
        },
        [
            {
                "env": {"VALUE": "first", "BRIDGE": "caller"},
                "hooks": {"Stop": [before]},
                "permissions": {"allow": ["Read", "Bash(echo *)"]},
                "language": "English",
            },
            {
                "env": {"VALUE": "last"},
                "hooks": {"Stop": [after]},
                "language": "Japanese",
                "deniedMcpServers": [{"serverName": "caller"}],
                "statusLine": {
                    "type": "command",
                    "command": "printf custom # comment",
                    "padding": 2,
                },
            },
        ],
        tmp_path,
    )
    assert merged["env"] == {"VALUE": "last", "BRIDGE": "required"}
    assert merged["hooks"]["Stop"] == [before, after, bridge]
    assert merged["permissions"]["allow"] == ["Read", "Bash(echo *)"]
    assert merged["deniedMcpServers"] == [{"serverName": "caller"}, {"serverName": "saved"}]
    assert merged["language"] == "Japanese"
    assert merged["statusLine"]["padding"] == 2
    assert "printf custom # comment\n" in merged["statusLine"]["command"]


@pytest.mark.parametrize(
    "caller",
    [
        {"disableAllHooks": True},
        {"allowManagedHooksOnly": True},
        {"hooks": {"Stop": {}}},
        {"cleanupPeriodDays": 0},
    ],
)
def test_invalid_bridge_controls_are_rejected(caller: dict, tmp_path: Path) -> None:
    with pytest.raises(validation.CallerSettingsError):
        settings._merge_caller_settings({"hooks": {}}, [caller], tmp_path)


@pytest.mark.parametrize("flag", sorted(settings._CLAUDE_REQUIRED_VALUE_FLAGS))
def test_settings_shaped_operands_stay_literal(flag: str) -> None:
    args = [
        flag,
        '--settings={"env":{"LITERAL":"yes"}}',
        "--settings",
        '{"env":{"REAL":"yes"}}',
        "--",
        "--settings",
        '{"env":{"POSITIONAL":"yes"}}',
    ]
    kept, callers = settings._pop_caller_settings(args, workspace=None)
    assert kept == [*args[:2], *args[4:]]
    assert callers == [{"env": {"REAL": "yes"}}]


@pytest.mark.parametrize("source", ["file", "inline"])
@pytest.mark.parametrize("wrapper_kind", ["plain", "env-split", "env-expanded"])
@pytest.mark.asyncio
async def test_terminal_composition_keeps_baseline_and_isolates_outputs(
    tmp_path: Path,
    validator: AsyncMock,
    source: str,
    wrapper_kind: str,
) -> None:
    bridge = tmp_path / "bridge"
    bridge.mkdir(mode=0o700)
    baseline = bridge / "claude-settings.json"
    baseline.write_text('{"hooks":{"Stop":[]},"env":{"BRIDGE":"yes"}}')
    original = baseline.read_bytes()
    instances = []
    for name in ("one", "two"):
        expanded = wrapper_kind == "env-expanded"
        split_wrapper = wrapper_kind != "plain"
        token, argument = f"synthetic-token-{name}", f"synthetic-argument-{name}"
        executable = tmp_path / "claude"
        expansion = ""
        if expanded:
            executable.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "capture = Path(os.environ['CAPTURE'])\n"
                "pending = capture.with_suffix('.tmp')\n"
                "pending.write_text(json.dumps({'token': os.environ['TOKEN'], "
                "'args': sys.argv[1:]}))\n"
                "pending.replace(capture)\n"
                "input()\n"
            )
            executable.chmod(0o700)
            expansion = (
                f"TOKEN=${{SENTINEL_SRC}} "
                f"CAPTURE={shlex.quote(str(tmp_path / f'{name}-capture.json'))} "
            )
        content = json.dumps({"env": {"CALLER": name}, "permissions": {"allow": ["Read"]}})
        value = content
        if source == "file":
            value = f"{name}.json"
            (tmp_path / value).write_text(content)
        caller_args = (
            [
                "-S",
                f"-i -u ERASE -C . EXAMPLE=wrapper {expansion}"
                f"{shlex.quote(str(executable)) if expanded else 'claude'} "
                f"{'--model=${ARGUMENT_SRC} ' if expanded else ''}"
                f"--settings {shlex.quote(value)}",
            ]
            if split_wrapper
            else ["--settings", value]
        )
        instance = _instance(tmp_path, [*caller_args, "--settings", str(baseline)], name=name)
        instance.command = "env" if split_wrapper else "claude"
        if expanded:
            instance.env.update(SENTINEL_SRC=token, ARGUMENT_SRC=argument)
        wrapper = env_wrapper_launch(instance.command, instance.args, instance.env)
        args_start = settings.claude_settings_args_start(
            instance.command, instance.args, len(caller_args), instance.env
        )
        await settings.prepare_claude_caller_settings(
            instance, bridge_dir=bridge, args_start=args_start
        )
        output = instance.private_dir / "claude-caller-settings.json"
        assert json.loads(output.read_text())["env"] == {"CALLER": name, "BRIDGE": "yes"}
        assert output.stat().st_mode & 0o777 == 0o600
        expected = ["--settings", str(baseline), "--settings", str(output)]
        if wrapper is not None:
            if expanded:
                assert all(token not in arg and argument not in arg for arg in instance.args)
            prepared = env_wrapper_launch(instance.command, instance.args, instance.env)
            assert prepared is not None
            assert prepared.environment == wrapper.environment
            assert prepared.chdir == wrapper.chdir
            assert prepared.command == wrapper.command
            assert prepared.args == [*wrapper.args[:-2], *expected]
            validation_wrapper = env_wrapper_launch(
                instance.command, validator.await_args.kwargs["wrapper_prefix"], instance.env
            )
            assert validation_wrapper is not None
            assert validation_wrapper.environment == wrapper.environment
            assert validation_wrapper.chdir == wrapper.chdir
            assert validation_wrapper.command == wrapper.command
            assert validation_wrapper.args == []
        else:
            assert instance.args == expected
        if expanded:
            capture = tmp_path / f"{name}-capture.json"
            master, slave = os.openpty()
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(program_status.__file__)),
                    "--state-file",
                    str(instance.private_dir / "program-status.json"),
                    "--app",
                    "claude-code",
                    "--",
                    instance.command,
                    *instance.args,
                ],
                cwd=tmp_path,
                env=instance.env,
                stdin=slave,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                await poll_until_async(capture.exists, timeout_s=5)
                child = json.loads(capture.read_text())
                assert child["token"] == token
                assert f"--model={argument}" in child["args"]
                assert child["args"][-4:] == expected
                if sys.platform == "linux":
                    relay_args = Path(f"/proc/{process.pid}/cmdline").read_bytes()
                    assert token.encode() not in relay_args
                    assert argument.encode() not in relay_args
                os.write(master, b"\n")
                _, stderr = process.communicate(timeout=5)
                assert process.returncode == 0, stderr
            finally:
                terminate_process(process)
                os.close(master)
                os.close(slave)
        instances.append(instance)
    await instances[0].close()
    assert not instances[0].private_dir.exists()
    assert (instances[1].private_dir / "claude-caller-settings.json").exists()
    assert baseline.read_bytes() == original
    await instances[1].close()
    assert not instances[1].private_dir.exists()
    assert list(bridge.iterdir()) == [baseline]
    assert validator.await_count == 2


@pytest.mark.asyncio
async def test_settings_read_uses_terminal_view_and_wrapper_directory(
    tmp_path: Path,
    validator: AsyncMock,
) -> None:
    bridge = tmp_path / "bridge"
    bridge.mkdir(mode=0o700)
    baseline = bridge / "claude-settings.json"
    baseline.write_text("{}")
    (tmp_path / "caller.json").write_text('{"env":{"FROM":"host"}}')
    prefix = ["-C", "sub", "EXAMPLE=wrapper", "claude"]
    instance = _instance(
        tmp_path, [*prefix, "--settings", "caller.json", "--settings", str(baseline)]
    )
    instance.command = "env"
    instance.sandbox_policy = SandboxPolicy("linux_bwrap", True, [], [], [], False)
    instance.os_env.read = AsyncMock(
        return_value={"content": '{"env":{"FROM":"terminal"}}', "encoding": "utf-8"}
    )
    await settings.prepare_claude_caller_settings(
        instance, bridge_dir=bridge, args_start=len(prefix)
    )
    instance.os_env.read.assert_awaited_once_with(
        str(tmp_path / "sub" / "caller.json"), max_bytes=1024 * 1024, regular_only=True
    )
    output = instance.private_dir / "claude-caller-settings.json"
    assert json.loads(output.read_text())["env"]["FROM"] == "terminal"
    assert instance.args[: len(prefix)] == prefix
    assert validator.await_args.kwargs["wrapper_prefix"] == prefix


@pytest.mark.asyncio
async def test_validator_refusal_does_not_publish_or_mutate_baseline(
    tmp_path: Path,
    validator: AsyncMock,
) -> None:
    bridge = tmp_path / "bridge"
    bridge.mkdir(mode=0o700)
    baseline = bridge / "claude-settings.json"
    baseline.write_text("{}")
    args = ["--settings", '{"language":0}', "--settings", str(baseline)]
    instance = _instance(tmp_path, list(args))
    validator.side_effect = validation.CallerSettingsError(
        validation.CallerSettingsErrorReason.INVALID_SETTINGS
    )
    with pytest.raises(validation.CallerSettingsError):
        await settings.prepare_claude_caller_settings(instance, bridge_dir=bridge, args_start=0)
    assert instance.args == args
    assert baseline.read_text() == "{}"
    assert list(instance.private_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_no_caller_settings_does_not_start_validation_or_create_files(
    tmp_path: Path,
    validator: AsyncMock,
) -> None:
    baseline = tmp_path / "bridge" / "claude-settings.json"
    args = ["--settings", str(baseline)]
    instance = _instance(tmp_path, args)
    await settings.prepare_claude_caller_settings(
        instance, bridge_dir=baseline.parent, args_start=0
    )
    assert instance.args == args
    assert list(instance.private_dir.iterdir()) == []
    validator.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary_args", [False, True], ids=["split-string", "ordinary-args"])
@pytest.mark.parametrize("sandboxed", [False, True], ids=["unsandboxed", "sandboxed"])
async def test_unsupported_env_split_settings_warn_without_disclosing_values(
    tmp_path: Path,
    validator: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    ordinary_args: bool,
    sandboxed: bool,
) -> None:
    baseline = tmp_path / "bridge" / "claude-settings.json"
    baseline.parent.mkdir(mode=0o700)
    baseline.write_text("{}")
    args = (
        ["-v", "claude", "--settings", '{"language":"English","private":"do-not-log"}']
        if ordinary_args
        else ["-S", "-v claude --settings private-caller.json"]
    )
    args.extend(["--settings", str(baseline)])
    instance = _instance(tmp_path, list(args))
    instance.command = "env"
    if sandboxed:
        instance.sandbox_policy = SandboxPolicy("linux_bwrap", True, [], [], [], False)
    validator.side_effect = validation.CallerSettingsError(
        validation.CallerSettingsErrorReason.VALIDATION_UNAVAILABLE
    )
    await settings.prepare_claude_caller_settings(
        instance,
        bridge_dir=baseline.parent,
        args_start=settings.claude_settings_args_start("env", args, 2, instance.env),
    )
    assert instance.args == args
    assert list(instance.private_dir.iterdir()) == []
    validator.assert_not_awaited()
    assert "unsupported_env_wrapper" in caplog.text
    assert "private-caller" not in caplog.text
    assert "do-not-log" not in caplog.text


@pytest.mark.parametrize("payload", ['{"secret":"do-not-log"', '["do-not-log"]', '{"x":NaN}'])
def test_unreadable_settings_fallback_is_redacted(
    payload: str, caplog: pytest.LogCaptureFixture
) -> None:
    args = ["--settings", payload]
    kept, callers = settings._pop_caller_settings(
        args, workspace=None, read_file=lambda _: payload, warn_unapplied=True
    )
    assert kept == args and callers == []
    assert "was not applied" in caplog.text
    assert "do-not-log" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_writer_finishes_before_terminal_cleanup() -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def write() -> None:
        started.set()
        assert release.wait(5)
        finished.set()

    task = asyncio.create_task(settings._run_claude_settings_step(write))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.parametrize(
    ("command", "prefix", "expected"),
    [
        ("claude", ["--settings", "configured.json"], 0),
        ("wrapper", ["--settings", "wrapper.json", "--"], 3),
        ("wrapper", ["--settings", "wrapper.json"], 2),
        ("env", ["-C", "sub", "claude", "--settings", "configured.json"], 3),
        ("env", ["-S", "claude --settings configured.json"], 0),
        ("env", ["--split-string=claude --settings='{}'"], 0),
        ("sh", ["-c", "claude --settings hidden.json", "--"], 3),
    ],
)
def test_known_argument_boundary_preserves_wrapper_options(
    command: str, prefix: list[str], expected: int
) -> None:
    args = [*prefix, "--settings", "caller.json"]
    assert settings.claude_settings_args_start(command, args, len(prefix), {}) == expected
