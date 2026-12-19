"""Compose caller settings in the terminal filesystem before native Claude starts."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import math
import os
import stat
from collections.abc import Callable, Collection, Mapping
from contextvars import copy_context
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)
_CALLER_SETTINGS_MAX_BYTES = 1024 * 1024
_SHELL_COMMANDS = frozenset(
    {"sh", "bash", "dash", "zsh", "ksh", "fish", "pwsh", "powershell", "cmd"}
)


def _is_selected_claude_command(command: str, selected_command: str | None) -> bool:
    name = Path(command).name.removesuffix(".exe")
    return name == "claude" or (
        command == selected_command and name not in _SHELL_COMMANDS and name != "env"
    )


def claude_settings_args_start(
    command: str,
    args: list[str],
    configured_count: int,
    env: Mapping[str, str],
    *,
    selected_command: str | None = None,
) -> int:
    """Keep wrapper options and shell payloads outside Claude settings parsing."""
    from omnigent.host.harness_startup import env_wrapper_launch

    name = Path(command).name.removesuffix(".exe")
    start = 0
    if name == "env":
        wrapper = env_wrapper_launch(command, args, env)
        if wrapper is None:
            return configured_count
        if selected_command == command:
            selected_command = wrapper.command
        command = wrapper.command
        start = len(args) - len(wrapper.args)
        name = Path(wrapper.command).name.removesuffix(".exe")
        if start < 0 or args[start:] != wrapper.args:
            # Split strings need semantic argument preparation in the terminal env.
            return (
                0 if _is_selected_claude_command(command, selected_command) else configured_count
            )
    if name == "claude":
        return start
    prefix = args[start:configured_count]
    if name not in _SHELL_COMMANDS:
        if "--" in prefix:
            return start + prefix.index("--") + 1
        if _is_selected_claude_command(command, selected_command):
            return start
    return configured_count


def capture_claude_user_settings_path(instance: TerminalInstance) -> None:
    """Capture the global settings file from the prepared terminal's launch context."""
    from omnigent.host.harness_startup import env_wrapper_launch
    from omnigent.inner.terminal import terminal_pane_environment
    from omnigent.onboarding.ambient import claude_user_settings_path

    if instance.os_env is None:
        return
    env = terminal_pane_environment(
        inherit_env=instance.inherit_env,
        env=instance.env,
        env_unset=instance.env_unset,
        sandbox_policy=instance.sandbox_policy,
    )
    cwd = instance.os_env.cwd
    wrapper = env_wrapper_launch(instance.command, instance.args, env)
    if wrapper is not None:
        if not wrapper.environment.inherit:
            env = {}
        for name in wrapper.environment.unset:
            env.pop(name, None)
        env.update(wrapper.environment.variables)
        if wrapper.chdir is not None:
            cwd = cwd / wrapper.chdir
    elif Path(instance.command).name == "env":
        return
    instance.claude_user_settings_path = claude_user_settings_path(cwd, env)


async def prepare_claude_caller_settings(
    instance: TerminalInstance,
    *,
    bridge_dir: Path,
    args_start: int,
    active_harnesses: Collection[str] | None = None,
    selected_command: str | None = None,
    shell_launch_env: Mapping[str, str] | None = None,
) -> None:
    """Compose into the new terminal's private directory without changing its baseline."""
    from omnigent.harnesses.claude_native.bridge import (
        _INVOCATION_SETTINGS_FILE,
        _atomic_write_user_json,
        _ensure_secure_dir,
    )
    from omnigent.harnesses.claude_native.settings_validation import validate_caller_settings
    from omnigent.host.harness_startup import env_wrapper_launch
    from omnigent.inner.terminal import terminal_pane_environment
    from omnigent.mcp_disabled_servers import apply_claude_settings

    if type(args_start) is not int or not 0 <= args_start <= len(instance.args):
        raise ValueError("Invalid Claude settings argument boundary")
    prefix, args = instance.args[:args_start], instance.args[args_start:]
    baseline_path = bridge_dir / _INVOCATION_SETTINGS_FILE
    environment = instance.os_env
    if environment is None:
        raise ValueError("Claude settings require the terminal filesystem")
    launch_env = terminal_pane_environment(
        inherit_env=instance.inherit_env,
        env=instance.env,
        env_unset=instance.env_unset,
        sandbox_policy=instance.sandbox_policy,
    )
    wrapper = env_wrapper_launch(instance.command, instance.args, launch_env)
    wrapper_start = len(instance.args) - len(wrapper.args) if wrapper is not None else 0
    preserve_split_wrapper = False
    workspace: Path | None = environment.cwd
    selected_target = selected_command
    if wrapper is not None and selected_command == instance.command:
        selected_target = wrapper.command
    if (
        wrapper is not None
        and _is_selected_claude_command(wrapper.command, selected_target)
        and (
            Path(wrapper.command).name.removesuffix(".exe") == "claude"
            or selected_command != instance.command
            or args_start <= max(wrapper_start, 0)
        )
    ):
        args = wrapper.args
        if wrapper_start >= 0 and instance.args[wrapper_start:] == args:
            prefix = instance.args[:wrapper_start]
        else:
            preserve_split_wrapper = True
            prefix = [] if wrapper.environment.inherit else ["-i"]
            for name in wrapper.environment.unset:
                prefix.extend(["-u", name])
            if wrapper.chdir is not None:
                prefix.extend(["-C", wrapper.chdir])
            prefix.extend(
                [
                    "--",
                    *(f"{name}={value}" for name, value in wrapper.environment.variables.items()),
                    wrapper.command,
                ]
            )
    elif Path(instance.command).name == "env" and (
        wrapper is None or wrapper_start < 0 or instance.args[wrapper_start:] != wrapper.args
    ):
        if any(
            "--settings" in arg
            for index, arg in enumerate(instance.args)
            if not (
                arg == "--settings"
                and instance.args[index + 1 : index + 2] == [str(baseline_path)]
            )
        ):
            _warn_unapplied_caller_settings("unsupported_env_wrapper")
        return
    if wrapper is not None and wrapper.chdir is not None:
        workspace = environment.cwd / wrapper.chdir
    paths: set[Path] = set()
    has_baseline = False

    def collect(path: Path) -> str:
        nonlocal has_baseline
        if path == baseline_path:
            has_baseline = True
        else:
            paths.add(path)
        raise ValueError("Deferred settings read")

    _, inline = _pop_caller_settings(args, workspace=workspace, read_file=collect)
    if not has_baseline:
        return
    if not (inline or paths):
        _pop_caller_settings(args, workspace=workspace, read_file=collect, warn_unapplied=True)
        return
    contents: dict[Path, str] = {}
    for path in paths:
        reason: str | None = None
        try:
            if not path.is_absolute():
                reason = "unsupported_wrapper_directory"
            elif instance.sandbox_policy is None or not instance.sandbox_policy.active:
                contents[path] = await _run_claude_settings_step(
                    functools.partial(_read_caller_settings, path)
                )
            else:
                result = await environment.read(
                    str(path), max_bytes=_CALLER_SETTINGS_MAX_BYTES, regular_only=True
                )
                content = result.get("content")
                if (
                    not result.get("error")
                    and not result.get("truncated")
                    and result.get("encoding") == "utf-8"
                    and isinstance(content, str)
                ):
                    contents[path] = content
                else:
                    reason = "terminal_read_unavailable"
        except (OSError, ValueError) as exc:
            reason = type(exc).__name__
        if reason is not None:
            _warn_unapplied_caller_settings(reason)

    def read_file(path: Path) -> str:
        if path not in contents:
            raise ValueError("Settings file unavailable in the terminal filesystem")
        return contents[path]

    def compose() -> tuple[list[str], dict[str, Any] | None]:
        kept, callers = _pop_caller_settings(
            args, workspace=workspace, read_file=read_file, warn_unapplied=True
        )
        if not callers:
            return kept, None
        _ensure_secure_dir(bridge_dir)
        baseline = json.loads(_read_caller_settings(baseline_path, nofollow=True))
        if not isinstance(baseline, dict):
            raise ValueError("Claude bridge settings are unavailable")
        if shell_launch_env is not None:
            from omnigent.harnesses.claude_native.shell_stdin import REAL_SHELL_ENV

            if REAL_SHELL_ENV in baseline.get("env", {}):
                # A framework selection must not mask the caller's own shell.
                baseline["env"] = {
                    key: value
                    for key, value in baseline.get("env", {}).items()
                    if key not in {"CLAUDE_CODE_SHELL", REAL_SHELL_ENV}
                }
        merged = _merge_caller_settings(baseline, callers, bridge_dir)
        if shell_launch_env is not None:
            from omnigent.harnesses.claude_native.shell_stdin import (
                claude_empty_stdin_env,
                claude_shell_launch_env,
            )

            settings_env = merged.get("env", {})
            shell_env = claude_empty_stdin_env(
                claude_shell_launch_env(
                    shell_launch_env, cwd=workspace, claude_args=args, flag_env=settings_env
                ),
                cwd=workspace,
            )
            merged["env"] = {**settings_env, **shell_env}
        # Inherited discovery already ran for this baseline; reapply saved denials
        # after caller composition so neither source can replace the other.
        merged = apply_claude_settings(
            merged,
            executor="claude-native",
            active_harnesses=active_harnesses,
            discover_inherited=False,
        )
        return kept, merged

    kept, settings = await _run_claude_settings_step(compose)
    if settings is None:
        return
    output = instance.private_dir / "claude-caller-settings.json"
    # Keep the canonical identity operand for older bridge readers. Claude uses
    # the final settings operand, whose lifetime is already owned by the terminal.
    # Retain split-string references: expanded values must not enter relay argv.
    semantic_args = args if preserve_split_wrapper else kept
    launch_args = list(instance.args) if preserve_split_wrapper else [*prefix, *kept]
    insertions: list[int] = []
    index = 0
    while index < len(semantic_args):
        if semantic_args[index] == "--":
            if preserve_split_wrapper:
                position = len(instance.args) - len(args) + index
                if position < 0 or instance.args[position:] != args[index:]:
                    _warn_unapplied_caller_settings("unsupported_env_wrapper")
                    return
                insertions.append(position)
            break
        if semantic_args[index] in _CLAUDE_REQUIRED_VALUE_FLAGS:
            index += 2
        elif semantic_args[index] == "--settings" and index + 1 < len(semantic_args):
            if not preserve_split_wrapper and semantic_args[index + 1] == str(baseline_path):
                insertions.append(len(prefix) + index + 2)
            index += 2
        else:
            index += 1
    if preserve_split_wrapper and not insertions:
        insertions.append(len(launch_args))
    for position in reversed(insertions):
        launch_args[position:position] = ["--settings", str(output)]
    await validate_caller_settings(
        instance, settings, wrapper_prefix=prefix, selected_command=selected_command
    )
    await _run_claude_settings_step(functools.partial(_atomic_write_user_json, output, settings))
    instance.args = launch_args


# Required operands may start with "--"; optional operands stop at the next option.
_CLAUDE_REQUIRED_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--advisor",
        "--agent",
        "--agent-color",
        "--agent-id",
        "--agent-name",
        "--agent-type",
        "--agents",
        "--allowedTools",
        "--allowed-tools",
        "--append-subagent-system-prompt",
        "--append-subagent-system-prompt-file",
        "--append-system-prompt",
        "--append-system-prompt-file",
        "--attach-serve",
        "--autocompact",
        "--betas",
        "--channels",
        "--client-data-url",
        "--correlation-id",
        "--dangerously-load-development-channels",
        "--debug-file",
        "--deep-link-cwd-b64",
        "--deep-link-last-fetch",
        "--deep-link-repo",
        "--disallowedTools",
        "--disallowed-tools",
        "--effort",
        "--environment",
        "--fallback-model",
        "--fast-mode",
        "--file",
        "--forward-home-settings",
        "--inherit-permission-mode",
        "--initialize-fields",
        "--input-format",
        "--instruction-dirs",
        "--json-schema",
        "--launch-model-request",
        "--lead-verify-key",
        "--managed-settings",
        "--max-budget-usd",
        "--max-thinking-tokens",
        "--max-turns",
        "--mcp-config",
        "--messaging-socket-path",
        "--metadata",
        "--model",
        "--name",
        "-n",
        "--on-branch",
        "--output-format",
        "--parent-session-id",
        "--permission-mode",
        "--permission-prompt-tool",
        "--permission-prompts",
        "--plan-mode-instructions",
        "--plugin-dir",
        "--plugin-dir-no-mcp",
        "--plugin-url",
        "--pool",
        "--prefill",
        "--prefill-b64",
        "--proactivity",
        "--project-config-root",
        "--ref",
        "--remote-control-session-name-prefix",
        "--resume-drops-turn",
        "--resume-session-at",
        "--rewind-files",
        "--runner-declares",
        "--sdk-url",
        "--session-began-as-copy",
        "--session-id",
        "--setting-sources",
        "--system-prompt",
        "--system-prompt-file",
        "--system-prompt-snapshot",
        "--task-budget",
        "--team-name",
        "--teammate-mode",
        "--thinking",
        "--thinking-display",
        "--tools",
        "--tree-ready-file",
        "--watch-artifact",
        "--watch-artifact-no-autoreact",
        "--workload",
    }
)


def _read_caller_settings(path: Path, *, nofollow: bool = False) -> str:
    """Read at most 1 MiB from a regular file without blocking on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if nofollow:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _CALLER_SETTINGS_MAX_BYTES:
            raise ValueError("caller settings require a regular file of at most 1 MiB")
        data = bytearray()
        while len(data) <= _CALLER_SETTINGS_MAX_BYTES:
            chunk = os.read(fd, _CALLER_SETTINGS_MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > _CALLER_SETTINGS_MAX_BYTES:
            raise ValueError("caller settings exceed 1 MiB")
        return data.decode("utf-8")
    finally:
        os.close(fd)


def _finite_settings_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("caller settings require finite JSON numbers")
    return number


def _pop_caller_settings(
    args: list[str],
    *,
    workspace: Path | None,
    read_file: Callable[[Path], str] | None = None,
    warn_unapplied: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    """
    Remove caller ``--settings`` flags from ``args`` and return their parsed values.

    Claude Code honours only the LAST ``--settings`` flag, so a caller's flag would
    be silently replaced by the invocation settings Omnigent appends. Each value
    is a JSON object or a regular file of at most 1 MiB. Unsupported or unreadable
    values stay in ``args`` untouched.

    :param args: Claude CLI argument list.
    :param workspace: Terminal workspace for relative settings paths.
    :param read_file: Reader authorized by the terminal's resolved policy.
        Without one, file flags remain untouched.
    :param warn_unapplied: Report parsing refusals during the final composition pass.
    :returns: ``(args without the merged flags, parsed settings in flag order)``.
    """
    kept: list[str] = []
    found: list[dict[str, Any]] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            kept.extend(args[i:])
            break
        if arg in _CLAUDE_REQUIRED_VALUE_FLAGS:
            kept.extend(args[i : i + 2])
            i += 2
            continue
        if arg == "--settings" and i + 1 < len(args):
            value, step = args[i + 1], 2
        elif arg.startswith("--settings="):
            value, step = arg.partition("=")[2], 1
        else:
            kept.append(arg)
            i += 1
            continue
        parsed: object = None
        payload: str | None = None
        try:
            inline = value.lstrip().startswith("{")
            settings_path = Path(value)
            if not inline and not settings_path.is_absolute() and workspace is not None:
                settings_path = workspace / settings_path
            if inline:
                payload = value
            else:
                if read_file is None:
                    raise ValueError("caller settings files require the terminal read policy")
                payload = read_file(settings_path)
        except (OSError, ValueError, RecursionError):
            pass
        if payload is not None:
            reason = "non_object"
            try:
                parsed = json.loads(
                    payload,
                    parse_float=_finite_settings_number,
                    parse_constant=_finite_settings_number,
                )
            except (ValueError, RecursionError):
                reason = "invalid_json"
            if not isinstance(parsed, dict) and warn_unapplied:
                _warn_unapplied_caller_settings(reason)
        if isinstance(parsed, dict):
            found.append(parsed)
        else:
            kept.extend(args[i : i + step])
        i += step
    return kept, found


def _warn_unapplied_caller_settings(reason: str) -> None:
    _logger.warning(
        "Claude caller settings input was not applied: reason=%s; "
        "preserving its original argument, which Claude may ignore",
        reason,
    )


async def _run_claude_settings_step[Result](
    operation: Callable[[], Result], *, dispose: Callable[[Result], None] | None = None
) -> Result:
    """Drain cancelled work and dispose any result the caller could not adopt."""
    from omnigent.inner._subprocess_lifecycle import await_cleanup_task

    # Loop shutdown must not cancel the completion signal before the thread finishes.
    loop = asyncio.get_running_loop()
    worker = loop.run_in_executor(None, copy_context().run, operation)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await await_cleanup_task(worker)
            if dispose is not None:
                cleanup = loop.run_in_executor(
                    None, copy_context().run, functools.partial(dispose, worker.result())
                )
                await await_cleanup_task(cleanup)
        raise


def _merge_caller_settings(
    settings: dict[str, Any], callers: list[dict[str, Any]], bridge_dir: Path
) -> dict[str, Any]:
    """
    Compose callers in flag order, then apply bridge precedence.

    Hooks require an object of event lists; caller entries precede bridge entries.
    Env and other maps merge direct members, replacing nested values; permission
    lists merge. The last caller MCP-denial list wins; saved denials append later.
    Chain a caller statusLine command after bridge context capture, replacing
    the global command. Local hook guards reject effective disableAllHooks=true
    or allowManagedHooksOnly=true; other CLI controls pass through. The finalizer
    validates the complete document with the selected CLI.

    :param settings: Omnigent's invocation settings.
    :param callers: Parsed caller settings, in flag order.
    :param bridge_dir: Bridge directory the statusLine capture writes into.
    :returns: The merged settings.
    :raises ValueError: Caller hooks cannot merge or disable required bridge hooks.
    """
    from omnigent.harnesses.claude_native.bridge import (
        _claude_config_edit_guard_enabled,
        _status_line_command,
    )
    from omnigent.harnesses.claude_native.settings_validation import (
        CallerSettingsError,
        CallerSettingsErrorReason,
    )

    caller_status: object = None
    merged: dict[str, Any] = {}
    for index, source in enumerate([*callers, settings]):
        if index == len(callers):
            caller_status = merged.get("statusLine")
        for key, value in source.items():
            previous = merged.get(key)
            if key == "hooks":
                if not isinstance(value, dict) or any(
                    not isinstance(entries, list) for entries in value.values()
                ):
                    raise CallerSettingsError(CallerSettingsErrorReason.INVALID_HOOKS)
                hooks = dict(previous) if isinstance(previous, dict) else {}
                for event, entries in value.items():
                    existing = hooks.get(event)
                    hooks[event] = [
                        *(existing if isinstance(existing, list) else []),
                        *entries,
                    ]
                merged[key] = hooks
            elif key == "permissions" and isinstance(value, dict):
                permissions = dict(previous) if isinstance(previous, dict) else {}
                for name, rules in value.items():
                    existing = permissions.get(name)
                    if isinstance(rules, list) and isinstance(existing, list):
                        permissions[name] = [
                            *existing,
                            *(rule for rule in rules if rule not in existing),
                        ]
                    else:
                        permissions[name] = rules
                merged[key] = permissions
            elif (
                key == "deniedMcpServers"
                and index == len(callers)
                and isinstance(value, list)
                and isinstance(previous, list)
            ):
                merged[key] = [*previous, *(entry for entry in value if entry not in previous)]
            elif isinstance(value, dict) and isinstance(previous, dict):
                merged[key] = {**previous, **value}
            else:
                merged[key] = value
    for flag in ("disableAllHooks", "allowManagedHooksOnly"):
        if merged.get(flag) is True:
            raise CallerSettingsError(CallerSettingsErrorReason.BRIDGE_HOOKS_DISABLED)
    if "cleanupPeriodDays" in merged:
        retention = merged["cleanupPeriodDays"]
        if (
            isinstance(retention, bool)
            or not isinstance(retention, (int, float))
            or retention <= 0
            or (isinstance(retention, float) and not retention.is_integer())
        ):
            raise CallerSettingsError(CallerSettingsErrorReason.INVALID_RETENTION)
    if isinstance(caller_status, dict):
        command = caller_status.get("command")
        if isinstance(command, str) and command.strip():
            merged["statusLine"] = {
                **caller_status,
                "type": "command",
                "command": _status_line_command(
                    bridge_dir, command, _claude_config_edit_guard_enabled()
                ),
            }
    return merged
